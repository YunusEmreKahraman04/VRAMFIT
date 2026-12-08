"""Cross-platform Tkinter sticky-note HUD (Windows / macOS / Linux fallback)."""

from __future__ import annotations

import collections
import http.client
import json
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import GIB
from .backends import http_json_get, query_ollama_ps, unload_ollama_model
from .hardware import GpuSnapshot, RamSnapshot, discover_gpus, read_ram_snapshot, select_gpu, subprocess_no_window_kwargs
from .hud_common import (
    build_bench_cmd,
    clamp_position,
    format_mini_table,
    list_json_reports,
    load_hud_config,
    render_sparkline,
    save_hud_config,
    short_gpu_name,
    stop_subprocess_safely,
)
from .reports import fmt_gb, fmt_tps, format_markdown_report

logger = logging.getLogger(__name__)


def run_tk_hud(endpoint_url: str, gpu_selector: str | None) -> int:
    import tkinter as tk
    from tkinter import ttk

    BG = "#0a0e18"
    BOX_BG = "#050911"
    BORDER_OUT = "#05080f"
    BORDER_IN = "#334155"
    TEXT = "#f1f5f9"
    MUTED = "#cbd5e1"
    ACCENT = "#38bdf8"
    OK = "#4ade80"
    WARN = "#fbbf24"
    BAD = "#ef4444"
    SWEET = "#fde047"

    class VramfitTkHud:
        def __init__(self) -> None:
            self.endpoint_url = endpoint_url.rstrip("/")
            self.gpus = discover_gpus()
            self.gpu = select_gpu(self.gpus, gpu_selector)

            saved = load_hud_config()
            self.pinned: bool = bool(saved.get("pinned", True))
            self.expanded: bool = bool(saved.get("expanded", False))
            self.alpha_mode: int = int(saved.get("alpha_mode", 0)) % 3
            self.alphas = (0.86, 0.72, 0.96)
            self.saved_pos = (int(saved["x"]), int(saved["y"])) if ("x" in saved and "y" in saved) else None

            self.running_proc: subprocess.Popen[str] | None = None
            self.run_state = "idle"
            self.current_step = ""
            self.latest_metric: dict[str, Any] = {}
            self.active_report: dict[str, Any] | None = None
            self.report_paths: list[Path] = []
            self.loaded_models: list[dict[str, Any]] = []
            self._cached_gpu_snap: GpuSnapshot | None = self.gpu.read() if self.gpu else None
            self._cached_ram_snap: RamSnapshot | None = read_ram_snapshot()
            self.spark_pts: collections.deque[float] = collections.deque([0.0] * 36, maxlen=36)
            self._alive = True
            self.lock = threading.Lock()
            self._drag_x = 0
            self._drag_y = 0

            self.root = tk.Tk()
            self.root.title("vramfit HUD")
            self.root.overrideredirect(True)
            self.root.attributes("-topmost", self.pinned)
            try:
                self.root.attributes("-alpha", self.alphas[self.alpha_mode])
            except tk.TclError as exc:
                logger.debug("Window alpha not supported: %s", exc)
            self.root.configure(bg=BORDER_OUT)

            self._build_ui()
            self._load_reports_and_latest()
            self._refresh_models_async()

            self.root.update_idletasks()
            if self.saved_pos is not None:
                cx, cy = clamp_position(
                    self.saved_pos[0],
                    self.saved_pos[1],
                    max(self.root.winfo_width(), 330),
                    max(self.root.winfo_height(), 220),
                    0,
                    0,
                    self.root.winfo_screenwidth(),
                    self.root.winfo_screenheight(),
                )
                self.root.geometry(f"+{cx}+{cy}")
            else:
                self._snap_corner("right")

            self._tick()
            threading.Thread(target=self._telemetry_loop, daemon=True).start()
            threading.Thread(target=self._ollama_ps_loop, daemon=True).start()

        def _build_ui(self) -> None:
            # Double-contour outer/inner frame so widget stands out over white backgrounds
            outer = tk.Frame(self.root, bg=BORDER_OUT, padx=2, pady=2)
            outer.pack(fill="both", expand=True)
            rim = tk.Frame(outer, bg=BORDER_IN, padx=1, pady=1)
            rim.pack(fill="both", expand=True)
            self.body = tk.Frame(rim, bg=BG, padx=10, pady=8, width=316)
            self.body.pack(fill="both", expand=True)

            for w in (outer, rim, self.body):
                w.bind("<ButtonPress-1>", self._start_drag)
                w.bind("<B1-Motion>", self._do_drag)
                w.bind("<ButtonRelease-1>", lambda _e: self._persist())

            # Top bar
            top = tk.Frame(self.body, bg=BG)
            top.pack(fill="x")
            top.bind("<ButtonPress-1>", self._start_drag)
            top.bind("<B1-Motion>", self._do_drag)

            tk.Label(top, text="VRAMFIT", fg=ACCENT, bg=BG, font=("TkDefaultFont", 9, "bold")).pack(side="left")
            self.lbl_status = tk.Label(top, text="● LIVE", fg=OK, bg=BG, font=("TkDefaultFont", 9, "bold"))
            self.lbl_status.pack(side="left", padx=(6, 0))

            for txt, cmd in (
                ("✕", self._close),
                ("▴" if self.expanded else "▾", self._toggle_drawer),
                ("📌", self._toggle_pin),
                ("◨", lambda: self._snap_corner("right")),
                ("◧", lambda: self._snap_corner("left")),
                ("◐", self._cycle_alpha),
            ):
                b = tk.Button(
                    top,
                    text=txt,
                    command=cmd,
                    bg=BOX_BG,
                    fg=TEXT,
                    activebackground="#1e293b",
                    activeforeground="#ffffff",
                    relief="flat",
                    bd=0,
                    padx=5,
                    pady=0,
                    font=("TkDefaultFont", 9),
                )
                b.pack(side="right", padx=1)
                if txt in ("▴", "▾"):
                    self.btn_expand = b

            # GPU + sensors
            gpu_row = tk.Frame(self.body, bg=BG)
            gpu_row.pack(fill="x", pady=(4, 2))
            gpu_txt = f"{short_gpu_name(self.gpu.name)} · {self.gpu.vram_total / GIB:.0f}G" if self.gpu else "No GPU sensor"
            tk.Label(gpu_row, text=gpu_txt, fg=MUTED, bg=BG, font=("TkDefaultFont", 8)).pack(side="left")
            self.lbl_sensors = tk.Label(gpu_row, text="", fg="#7dd3fc", bg=BG, font=("TkFixedFont", 8, "bold"))
            self.lbl_sensors.pack(side="right")

            # VRAM header + canvas bar
            vrow = tk.Frame(self.body, bg=BG)
            vrow.pack(fill="x")
            tk.Label(vrow, text="VRAM", fg=MUTED, bg=BG, font=("TkDefaultFont", 8)).pack(side="left")
            self.lbl_vram = tk.Label(vrow, text="-", fg=TEXT, bg=BG, font=("TkFixedFont", 8))
            self.lbl_vram.pack(side="right")

            self.vram_canvas = tk.Canvas(self.body, height=8, bg=BOX_BG, highlightthickness=1, highlightbackground=BORDER_IN)
            self.vram_canvas.pack(fill="x", pady=(2, 4))
            self.vram_rect = self.vram_canvas.create_rectangle(0, 0, 0, 8, fill=OK, width=0)

            self.lbl_spark = tk.Label(
                self.body, text="▁" * 36, fg=ACCENT, bg=BOX_BG, anchor="w", padx=4, font=("TkFixedFont", 9)
            )
            self.lbl_spark.pack(fill="x", pady=(0, 3))

            self.lbl_mem2 = tk.Label(self.body, text="RAM: -", fg=MUTED, bg=BG, anchor="w", font=("TkFixedFont", 8))
            self.lbl_mem2.pack(fill="x")

            # Ollama loaded row + eject
            lrow = tk.Frame(self.body, bg=BOX_BG, padx=5, pady=3, highlightthickness=1, highlightbackground="#1e3a5f")
            lrow.pack(fill="x", pady=(4, 4))
            self.lbl_loaded = tk.Label(lrow, text="Ollama: checking...", fg="#94a3b8", bg=BOX_BG, anchor="w", font=("TkFixedFont", 8))
            self.lbl_loaded.pack(side="left", fill="x", expand=True)
            self.btn_eject = tk.Button(
                lrow, text="⏏", command=self._on_eject, bg=BG, fg=WARN, relief="flat", bd=0, padx=5, state="disabled"
            )
            self.btn_eject.pack(side="right")

            # 3-stat boxes
            srow = tk.Frame(self.body, bg=BG)
            srow.pack(fill="x", pady=(1, 3))
            self.val_prefill = self._stat_box(srow, "PREFILL")
            self.val_gen = self._stat_box(srow, "GEN")
            self.val_peak = self._stat_box(srow, "PEAK")

            # Sweet spot + step
            frow = tk.Frame(self.body, bg=BG)
            frow.pack(fill="x")
            self.lbl_sweet = tk.Label(frow, text="★ No report yet", fg=SWEET, bg=BG, font=("TkDefaultFont", 8, "bold"))
            self.lbl_sweet.pack(side="left")
            self.lbl_step = tk.Label(frow, text="", fg=MUTED, bg=BG, font=("TkFixedFont", 8))
            self.lbl_step.pack(side="right")

            # Expandable drawer
            self.drawer = tk.Frame(self.body, bg=BG, pady=6)
            r1 = tk.Frame(self.drawer, bg=BG)
            r1.pack(fill="x", pady=(0, 4))
            self.model_var = tk.StringVar(value="qwen3:14b")
            self.cmb_model = ttk.Combobox(r1, textvariable=self.model_var, state="readonly", width=18)
            self.cmb_model.pack(side="left", fill="x", expand=True, padx=(0, 4))
            self.preset_var = tk.StringVar(value="4K–32K")
            self.cmb_preset = ttk.Combobox(
                r1, textvariable=self.preset_var, values=("4K–32K", "2K–16K", "32K–64K", "Find Max"), state="readonly", width=9
            )
            self.cmb_preset.pack(side="right")

            r2 = tk.Frame(self.drawer, bg=BG)
            r2.pack(fill="x", pady=(0, 4))
            self.btn_start = tk.Button(r2, text="▶ Run", command=self._on_start, bg=ACCENT, fg="#06131f", relief="flat", padx=8)
            self.btn_start.pack(side="left", padx=(0, 4))
            self.btn_stop = tk.Button(r2, text="■ Stop", command=self._on_stop, bg=BAD, fg="#ffffff", relief="flat", padx=8)
            self.report_var = tk.StringVar()
            self.cmb_report = ttk.Combobox(r2, textvariable=self.report_var, state="readonly", width=14)
            self.cmb_report.pack(side="left", fill="x", expand=True, padx=(0, 4))
            self.cmb_report.bind("<<ComboboxSelected>>", self._on_report_selected)
            self.btn_md = tk.Button(r2, text="📋 MD", command=self._on_copy_md, bg=BOX_BG, fg=TEXT, relief="flat", padx=5)
            self.btn_md.pack(side="right")

            self.lbl_table = tk.Label(
                self.drawer,
                text="No measurements yet.",
                fg=TEXT,
                bg=BOX_BG,
                justify="left",
                anchor="nw",
                padx=6,
                pady=5,
                font=("TkFixedFont", 8),
            )
            self.lbl_table.pack(fill="x")
            if self.expanded:
                self.drawer.pack(fill="x")

        def _stat_box(self, parent: tk.Frame, title: str) -> tk.Label:
            f = tk.Frame(parent, bg=BOX_BG, padx=6, pady=4, highlightthickness=1, highlightbackground=BORDER_IN)
            f.pack(side="left", fill="x", expand=True, padx=2)
            tk.Label(f, text=title, fg="#94a3b8", bg=BOX_BG, anchor="w", font=("TkDefaultFont", 7)).pack(fill="x")
            v = tk.Label(f, text="-", fg="#ffffff", bg=BOX_BG, anchor="w", font=("TkFixedFont", 9, "bold"))
            v.pack(fill="x")
            return v

        def _start_drag(self, ev: Any) -> None:
            self._drag_x = ev.x
            self._drag_y = ev.y

        def _do_drag(self, ev: Any) -> None:
            x = self.root.winfo_x() + ev.x - self._drag_x
            y = self.root.winfo_y() + ev.y - self._drag_y
            self.root.geometry(f"+{x}+{y}")

        def _snap_corner(self, side: str) -> None:
            self.root.update_idletasks()
            sw = self.root.winfo_screenwidth()
            w = max(self.root.winfo_width(), 330)
            x = 16 if side == "left" else max(16, sw - w - 16)
            self.root.geometry(f"+{x}+24")
            self._persist()

        def _cycle_alpha(self) -> None:
            self.alpha_mode = (self.alpha_mode + 1) % 3
            try:
                self.root.attributes("-alpha", self.alphas[self.alpha_mode])
            except tk.TclError as exc:
                logger.debug("Window alpha update failed: %s", exc)
            self._persist()

        def _toggle_pin(self) -> None:
            self.pinned = not self.pinned
            self.root.attributes("-topmost", self.pinned)
            self._persist()

        def _toggle_drawer(self) -> None:
            self.expanded = not self.expanded
            if self.expanded:
                self.drawer.pack(fill="x")
                self.btn_expand.configure(text="▴")
            else:
                self.drawer.pack_forget()
                self.btn_expand.configure(text="▾")
            self._persist()

        def _persist(self) -> None:
            save_hud_config(
                {
                    "x": self.root.winfo_x(),
                    "y": self.root.winfo_y(),
                    "pinned": self.pinned,
                    "alpha_mode": self.alpha_mode,
                    "expanded": self.expanded,
                }
            )

        def _telemetry_loop(self) -> None:
            """Poll GPU & RAM off the main Tk thread so nvidia-smi never freezes dragging."""
            interval = 1.0 if (self.gpu and self.gpu.vendor == "nvidia") else 0.6
            while self._alive:
                g_snap = self.gpu.read() if self.gpu else None
                r_snap = read_ram_snapshot()
                with self.lock:
                    self._cached_gpu_snap = g_snap
                    self._cached_ram_snap = r_snap
                time.sleep(interval)

        def _ollama_ps_loop(self) -> None:
            while self._alive:
                models = query_ollama_ps(self.endpoint_url, timeout=2.0)
                with self.lock:
                    self.loaded_models = models
                self.root.after(0, self._render_loaded, models)
                time.sleep(2.0)

        def _render_loaded(self, models: list[dict[str, Any]]) -> None:
            if not models:
                self.lbl_loaded.configure(text="VRAM idle (no loaded Ollama model)", fg="#94a3b8")
                self.btn_eject.configure(state="disabled")
                return
            m = models[0]
            gb = m["size_vram_bytes"] / GIB
            pct = m["gpu_pct"]
            if pct < 98.0:
                self.lbl_loaded.configure(text=f"⚠ {m['name']} · {pct:.0f}% GPU ({gb:.1f}G)", fg=WARN)
            else:
                self.lbl_loaded.configure(text=f"● {m['name']} · 100% GPU ({gb:.1f}G)", fg=OK)
            self.btn_eject.configure(state="normal")

        def _on_eject(self) -> None:
            with self.lock:
                names = [m["name"] for m in self.loaded_models if m.get("name")]
            if not names:
                return
            self.btn_eject.configure(state="disabled")
            self.lbl_loaded.configure(text="Unloading VRAM...")

            def worker() -> None:
                for n in names:
                    unload_ollama_model(self.endpoint_url, n)
                time.sleep(0.4)
                models = query_ollama_ps(self.endpoint_url, timeout=2.0)
                self.root.after(0, self._render_loaded, models)

            threading.Thread(target=worker, daemon=True).start()

        def _on_copy_md(self) -> None:
            if not self.active_report:
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(format_markdown_report(self.active_report))
            self.btn_md.configure(text="✓ MD")
            self.root.after(1500, lambda: self.btn_md.configure(text="📋 MD"))

        def _refresh_models_async(self) -> None:
            def worker() -> None:
                models: list[str] = []
                try:
                    st, data = http_json_get(f"{self.endpoint_url}/v1/models", timeout=3.0)
                    if st == 200 and isinstance(data, dict):
                        models = [str(x["id"]) for x in (data.get("data") or []) if isinstance(x, dict) and x.get("id")]
                except (OSError, http.client.HTTPException, TimeoutError, ValueError) as exc:
                    logger.debug("Tk HUD model refresh failed: %s", exc)
                self.root.after(0, self._set_models, models or ["qwen3:14b"])

            threading.Thread(target=worker, daemon=True).start()

        def _set_models(self, models: list[str]) -> None:
            self.cmb_model["values"] = models
            pick = next((m for m in models if "qwen3:14b" in m), models[0])
            self.model_var.set(pick)

        def _load_reports_and_latest(self, select_name: str | None = None) -> None:
            self.report_paths = list_json_reports()
            names = [p.name for p in self.report_paths]
            self.cmb_report["values"] = names
            if names:
                idx = names.index(select_name) if (select_name and select_name in names) else 0
                self.report_var.set(names[idx])
                self._apply_report(self.report_paths[idx])

        def _on_report_selected(self, _ev: Any) -> None:
            sel = self.report_var.get()
            for p in self.report_paths:
                if p.name == sel:
                    self._apply_report(p)
                    break

        def _apply_report(self, path: Path) -> None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                logger.debug("Failed loading report %s: %s", path, exc)
                return
            self.active_report = data
            sw = data.get("sweet_spot")
            results = data.get("results") or []
            ok_rows = [r for r in results if r.get("status") == "OK"]
            ref = sw or (ok_rows[-1] if ok_rows else None)
            if ref:
                self.val_prefill.configure(text=fmt_tps(ref.get("prefill_tps")))
                self.val_gen.configure(text=fmt_tps(ref.get("gen_tps")))
                self.val_peak.configure(text=fmt_gb(ref.get("peak_vram_bytes")))
            self.lbl_sweet.configure(
                text=f"★ Sweet: ctx={sw['context']} · {fmt_tps(sw.get('gen_tps'))}" if sw else "★ No Sweet Spot"
            )
            self.lbl_table.configure(text=format_mini_table(results, sw))

        def _on_start(self) -> None:
            if self.running_proc is not None and self.running_proc.poll() is None:
                return
            cmd, out_path = build_bench_cmd(
                self.endpoint_url, self.model_var.get() or "qwen3:14b", self.preset_var.get(), self.gpu.id if self.gpu else None
            )
            self.run_state = "running"
            self.current_step = "Starting..."
            self.btn_start.pack_forget()
            self.btn_stop.pack(side="left", padx=(0, 4), before=self.cmb_report)
            self.lbl_table.configure(text=f"Running: {self.model_var.get()} ({self.preset_var.get()})\n...")
            self.running_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                **subprocess_no_window_kwargs(),
            )
            threading.Thread(target=self._watch_bench, args=(self.running_proc, out_path), daemon=True).start()

        def _watch_bench(self, proc: subprocess.Popen[str], out_path: Path) -> None:
            assert proc.stdout is not None
            live_rows: list[dict[str, Any]] = []
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("event") == "step_start":
                    with self.lock:
                        self.current_step = f"ctx={ev.get('ctx')}"
                elif ev.get("event") == "step_done" and isinstance(ev.get("result"), dict):
                    r = ev["result"]
                    live_rows.append(r)
                    with self.lock:
                        self.latest_metric = {
                            "prefill": fmt_tps(r.get("prefill_tps")),
                            "gen": fmt_tps(r.get("gen_tps")),
                            "peak": fmt_gb(r.get("peak_vram_bytes")),
                        }
                    table_txt = format_mini_table(live_rows)
                    self.root.after(0, lambda t=table_txt: self.lbl_table.configure(text=t))
            rc = proc.wait()
            self.root.after(0, self._on_finished, rc, out_path)

        def _on_finished(self, rc: int, out_path: Path) -> None:
            self.running_proc = None
            self.run_state = "idle" if rc == 0 else "error"
            self.current_step = ""
            self.btn_stop.pack_forget()
            self.btn_start.pack(side="left", padx=(0, 4), before=self.cmb_report)
            if out_path.is_file():
                self._load_reports_and_latest(select_name=out_path.name)

        def _on_stop(self) -> None:
            stop_subprocess_safely(self.running_proc)

        def _tick(self) -> None:
            if not self._alive:
                return
            with self.lock:
                gpu_snap = self._cached_gpu_snap
                ram_snap = self._cached_ram_snap
                st = self.run_state
                step = self.current_step
                lm = dict(self.latest_metric)

            if gpu_snap is not None and gpu_snap.vram_total > 0:
                pct = (gpu_snap.vram_used / gpu_snap.vram_total) * 100.0
                self.lbl_vram.configure(
                    text=f"{gpu_snap.vram_used / GIB:.2f} / {gpu_snap.vram_total / GIB:.2f} GB ({pct:.1f}%)"
                )
                cw = max(self.vram_canvas.winfo_width(), 290)
                col = BAD if pct >= 90 else (WARN if pct >= 75 else OK)
                self.vram_canvas.coords(self.vram_rect, 0, 0, int((pct / 100.0) * cw), 8)
                self.vram_canvas.itemconfig(self.vram_rect, fill=col)
                self.spark_pts.append(pct)
                self.lbl_spark.configure(text=render_sparkline(list(self.spark_pts)))

                sens = []
                if gpu_snap.temp_c is not None:
                    sens.append(f"{gpu_snap.temp_c:.0f}°C")
                if gpu_snap.power_w is not None:
                    sens.append(f"{gpu_snap.power_w:.0f}W")
                if gpu_snap.gpu_util_pct is not None:
                    sens.append(f"{gpu_snap.gpu_util_pct:.0f}%")
                self.lbl_sensors.configure(text=" · ".join(sens))

            parts = []
            if gpu_snap is not None and gpu_snap.gtt_used is not None:
                parts.append(f"GTT: {gpu_snap.gtt_used / GIB:.2f} GB")
            if ram_snap is not None:
                parts.append(f"RAM: {ram_snap.used / GIB:.1f}/{ram_snap.total / GIB:.1f} GB")
            if parts:
                self.lbl_mem2.configure(text="  |  ".join(parts))

            if st == "running":
                self.lbl_status.configure(text="● RUN", fg=WARN)
                self.lbl_step.configure(text=step)
                if lm:
                    self.val_prefill.configure(text=lm.get("prefill", "-"))
                    self.val_gen.configure(text=lm.get("gen", "-"))
                    self.val_peak.configure(text=lm.get("peak", "-"))
            elif st == "error":
                self.lbl_status.configure(text="● ERR", fg=BAD)
                self.lbl_step.configure(text="")
            else:
                self.lbl_status.configure(text="● LIVE", fg=OK)
                self.lbl_step.configure(text="")

            self.root.after(600, self._tick)

        def _close(self) -> None:
            self._alive = False
            self._persist()
            self._on_stop()
            self.root.destroy()

        def run(self) -> int:
            self.root.mainloop()
            return 0

    return VramfitTkHud().run()
