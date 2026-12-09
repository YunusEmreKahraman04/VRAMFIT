"""Toolkit-agnostic controller shared by GTK3 and Tkinter HUD views."""

from __future__ import annotations

import http.client
import json
import logging
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .backends import http_json_get, query_ollama_ps, unload_ollama_model
from .hardware import (
    GpuDevice,
    GpuSnapshot,
    RamSnapshot,
    VramProcess,
    discover_gpus,
    list_vram_processes,
    merge_ollama_vram_processes,
    read_ram_snapshot,
    select_gpu,
    subprocess_no_window_kwargs,
)
from .hud_common import (
    AlertEvaluator,
    AlertStatus,
    IdleUnloadTracker,
    build_bench_cmd,
    build_bench_env,
    format_mini_table,
    send_desktop_notification,
    stop_subprocess_safely,
)
from .reports import fmt_gb, fmt_tps

logger = logging.getLogger(__name__)


@dataclass
class HudState:
    gpu: GpuDevice | None
    gpu_snap: GpuSnapshot | None
    ram_snap: RamSnapshot | None
    loaded_models: list[dict[str, Any]] = field(default_factory=list)
    top_processes: list[VramProcess] = field(default_factory=list)
    alert: AlertStatus = field(default_factory=AlertStatus)
    auto_unload_enabled: bool = False
    auto_unload_sec: int = 120
    idle_remaining_sec: int | None = None
    notify_enabled: bool = True
    run_state: str = "idle"  # "idle" | "running" | "error"
    current_step: str = ""
    latest_metric: dict[str, str] = field(default_factory=dict)


class HudController:
    """Owns all background threads (GPU/RAM telemetry, Ollama /api/ps, Top Processes, Idle Auto-Unload, benchmark)."""

    def __init__(
        self,
        endpoint_url: str,
        gpu_selector: str | None = None,
        start_threads: bool = True,
        auto_unload_enabled: bool = False,
        auto_unload_sec: int = 120,
        notify_enabled: bool = True,
    ) -> None:
        self.endpoint_url = endpoint_url.rstrip("/")
        self.gpus: list[GpuDevice] = discover_gpus()
        self.gpu: GpuDevice | None = select_gpu(self.gpus, gpu_selector)

        self._lock = threading.Lock()
        self._alive = True
        self._gpu_snap: GpuSnapshot | None = self.gpu.read() if self.gpu else None
        self._ram_snap: RamSnapshot | None = read_ram_snapshot()
        self._loaded_models: list[dict[str, Any]] = []
        self._raw_processes: list[VramProcess] = []
        self._top_processes: list[VramProcess] = []
        self._procs_poll_active: bool = True
        self._alert: AlertStatus = AlertStatus()
        self._alert_eval = AlertEvaluator()
        self._notify_enabled: bool = notify_enabled
        self._idle_tracker = IdleUnloadTracker(enabled=auto_unload_enabled, timeout_sec=auto_unload_sec)
        self._idle_remaining_sec: int | None = None
        self._auto_unloading: bool = False
        self._run_state: str = "idle"
        self._current_step: str = ""
        self._latest_metric: dict[str, str] = {}
        self._proc: subprocess.Popen[str] | None = None

        if start_threads:
            threading.Thread(target=self._telemetry_loop, daemon=True).start()
            threading.Thread(target=self._ollama_ps_loop, daemon=True).start()
            threading.Thread(target=self._processes_loop, daemon=True).start()

    def set_endpoint_url(self, url: str) -> str:
        clean = url.strip().rstrip("/")
        if clean and not clean.startswith(("http://", "https://")):
            clean = f"http://{clean}"
        if clean:
            with self._lock:
                self.endpoint_url = clean
        return self.endpoint_url

    def set_gpu_by_id(self, gpu_id: str) -> GpuDevice | None:
        for g in self.gpus:
            if g.id == gpu_id:
                snap = g.read()
                with self._lock:
                    self.gpu = g
                    self._gpu_snap = snap
                    self._alert_eval = AlertEvaluator()
                return g
        return self.gpu

    def set_processes_polling(self, active: bool) -> None:
        with self._lock:
            self._procs_poll_active = active

    def set_notify_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._notify_enabled = bool(enabled)

    def set_auto_unload(self, enabled: bool, timeout_sec: int | None = None) -> None:
        with self._lock:
            self._idle_tracker.configure(enabled=bool(enabled), timeout_sec=timeout_sec)
            if not enabled:
                self._idle_remaining_sec = None

    def snapshot(self) -> HudState:
        with self._lock:
            return HudState(
                gpu=self.gpu,
                gpu_snap=self._gpu_snap,
                ram_snap=self._ram_snap,
                loaded_models=list(self._loaded_models),
                top_processes=list(self._top_processes),
                alert=self._alert,
                auto_unload_enabled=self._idle_tracker.enabled,
                auto_unload_sec=self._idle_tracker.timeout_sec,
                idle_remaining_sec=self._idle_remaining_sec,
                notify_enabled=self._notify_enabled,
                run_state=self._run_state,
                current_step=self._current_step,
                latest_metric=dict(self._latest_metric),
            )

    def _telemetry_loop(self) -> None:
        while self._alive:
            with self._lock:
                gpu = self.gpu
            interval = 1.0 if (gpu and (gpu.vendor == "nvidia" or gpu.windows_luid is not None)) else 0.5
            g_snap = gpu.read() if gpu else None
            r_snap = read_ram_snapshot()

            trigger_notify: tuple[str, str, str] | None = None
            trigger_auto_unload = False
            now = time.monotonic()

            with self._lock:
                self._gpu_snap = g_snap
                self._ram_snap = r_snap
                alert, should_notify = self._alert_eval.evaluate(g_snap, now=now)
                self._alert = alert
                if should_notify and self._notify_enabled and alert.level in ("warn", "crit"):
                    urg = "critical" if alert.level == "crit" else "normal"
                    trigger_notify = (f"vramfit · {alert.badge}", alert.detail, urg)

                has_models = bool(self._loaded_models)
                is_bench = self._proc is not None and self._proc.poll() is None
                gpu_util = g_snap.gpu_util_pct if g_snap is not None else None
                should_unload, rem_sec = self._idle_tracker.update(
                    now=now,
                    has_loaded_models=has_models,
                    gpu_util_pct=gpu_util,
                    is_benchmark_running=is_bench,
                )
                self._idle_remaining_sec = rem_sec
                if should_unload and not self._auto_unloading:
                    self._auto_unloading = True
                    trigger_auto_unload = True

            if trigger_notify is not None:
                send_desktop_notification(*trigger_notify)

            if trigger_auto_unload:
                self._run_idle_auto_unload()

            time.sleep(interval)

    def _run_idle_auto_unload(self) -> None:
        with self._lock:
            url = self.endpoint_url
            names = [str(m["name"]) for m in self._loaded_models if m.get("name")]
            notify = self._notify_enabled
            mins = max(1, round(self._idle_tracker.timeout_sec / 60.0))

        def worker() -> None:
            try:
                for name in names:
                    unload_ollama_model(url, name)
                time.sleep(0.35)
                models = query_ollama_ps(url, timeout=2.0)
                with self._lock:
                    self._loaded_models = models
                    self._top_processes = merge_ollama_vram_processes(self._raw_processes, models, limit=5)
                if notify and names:
                    send_desktop_notification(
                        "vramfit · Idle Auto-Unload",
                        f"Freed VRAM by unloading {', '.join(names)} after {mins}m idle.",
                        urgency="low",
                    )
            finally:
                with self._lock:
                    self._auto_unloading = False

        threading.Thread(target=worker, daemon=True).start()

    def _ollama_ps_loop(self) -> None:
        while self._alive:
            with self._lock:
                url = self.endpoint_url
            models = query_ollama_ps(url, timeout=2.0)
            with self._lock:
                self._loaded_models = models
                self._top_processes = merge_ollama_vram_processes(self._raw_processes, models, limit=5)
            time.sleep(2.0)

    def _processes_loop(self) -> None:
        first_run = True
        while self._alive:
            with self._lock:
                active = self._procs_poll_active or first_run
                gpu = self.gpu
            if active:
                first_run = False
                procs = list_vram_processes(gpu, limit=5)
                with self._lock:
                    self._raw_processes = procs
                    self._top_processes = merge_ollama_vram_processes(procs, self._loaded_models, limit=5)
            time.sleep(3.0)

    def refresh_processes_now_async(self) -> None:
        def worker() -> None:
            with self._lock:
                gpu = self.gpu
            procs = list_vram_processes(gpu, limit=5)
            with self._lock:
                self._raw_processes = procs
                self._top_processes = merge_ollama_vram_processes(procs, self._loaded_models, limit=5)

        threading.Thread(target=worker, daemon=True).start()

    def refresh_models_async(self, on_done: Callable[[list[str]], None]) -> None:
        def worker() -> None:
            with self._lock:
                url = self.endpoint_url
            models: list[str] = []
            try:
                st, data = http_json_get(f"{url}/v1/models", timeout=3.0)
                if st == 200 and isinstance(data, dict):
                    models = [str(x["id"]) for x in (data.get("data") or []) if isinstance(x, dict) and x.get("id")]
            except (OSError, http.client.HTTPException, TimeoutError, ValueError) as exc:
                logger.debug("Model refresh failed for %s: %s", url, exc)
            on_done(models)

        threading.Thread(target=worker, daemon=True).start()

    def unload_models_async(self, on_done: Callable[[list[dict[str, Any]]], None]) -> bool:
        with self._lock:
            url = self.endpoint_url
            names = [m["name"] for m in self._loaded_models if m.get("name")]
        if not names:
            return False

        def worker() -> None:
            for name in names:
                unload_ollama_model(url, name)
            time.sleep(0.35)
            models = query_ollama_ps(url, timeout=2.0)
            with self._lock:
                self._loaded_models = models
                self._top_processes = merge_ollama_vram_processes(self._raw_processes, models, limit=5)
            on_done(models)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start_bench(
        self,
        model: str,
        preset: str,
        on_table: Callable[[str], None],
        on_finish: Callable[[int, Path], None],
        gguf_path: str | None = None,
        on_rows: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> bool:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return False
            url = self.endpoint_url
            gpu_id = self.gpu.id if self.gpu else None

        try:
            cmd, out_path = build_bench_cmd(url, model, preset, gpu_id, gguf_path=gguf_path)
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=build_bench_env(),
                **subprocess_no_window_kwargs(),
            )
        except OSError as exc:
            logger.error("Failed to start benchmark CLI: %s", exc)
            with self._lock:
                self._run_state = "error"
                self._current_step = ""
            on_table(f"Benchmark error:\n{exc}")
            return False

        with self._lock:
            self._proc = proc
            self._run_state = "running"
            self._current_step = "Starting..."
            self._latest_metric = {}

        stderr_tail: list[str] = []

        def drain_stderr() -> None:
            if proc.stderr is None:
                return
            for raw_err in proc.stderr:
                line_err = raw_err.strip()
                if line_err:
                    stderr_tail.append(line_err)
                    if len(stderr_tail) > 12:
                        del stderr_tail[0]

        def watcher() -> None:
            assert proc.stdout is not None
            err_t = threading.Thread(target=drain_stderr, daemon=True)
            err_t.start()
            live_rows: list[dict[str, Any]] = []
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                etype = ev.get("event")
                if etype == "step_start":
                    with self._lock:
                        self._current_step = f"ctx={ev.get('ctx')}"
                elif etype == "step_done" and isinstance(ev.get("result"), dict):
                    r = ev["result"]
                    live_rows.append(r)
                    with self._lock:
                        self._latest_metric = {
                            "prefill": fmt_tps(r.get("prefill_tps")),
                            "gen": fmt_tps(r.get("gen_tps")),
                            "peak": fmt_gb(r.get("peak_vram_bytes")),
                        }
                    if on_rows is not None:
                        on_rows(list(live_rows))
                    else:
                        on_table(format_mini_table(live_rows))

            rc = proc.wait()
            err_t.join(timeout=1.0)
            with self._lock:
                if self._proc is proc:
                    self._proc = None
                self._run_state = "idle" if rc == 0 else "error"
                self._current_step = ""
            if rc != 0 and not live_rows:
                detail = "\n".join(stderr_tail[-3:]) if stderr_tail else f"vramfit exited with code {rc}"
                on_table(f"Benchmark failed (exit {rc}):\n{detail}")
            on_finish(rc, out_path)

        threading.Thread(target=watcher, daemon=True).start()
        return True

    def stop_bench(self) -> None:
        with self._lock:
            proc = self._proc
        stop_subprocess_safely(proc)

    def shutdown(self) -> None:
        self._alive = False
        self.stop_bench()
