"""Shared helpers for the desktop sticky HUD (GTK3 and Tkinter backends)."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import GIB, MIB
from .hardware import GpuSnapshot, VramProcess, subprocess_no_window_kwargs

logger = logging.getLogger(__name__)

REPO_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path.home() / ".config" / "vramfit" / "hud.json"
SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def resolve_asset_path(filename: str) -> Path | None:
    """Resolve an asset file across source clones, PyInstaller bundles, and Linux system installs."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "assets" / filename)
    candidates.append(REPO_DIR / "assets" / filename)
    candidates.append(Path("/usr/share/vramfit/assets") / filename)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def resolve_cli_invocation() -> list[str]:
    """Return the argv prefix to launch vramfit CLI from both normal Python and frozen PyInstaller binaries."""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        exe_name = "vramfit.exe" if platform.system() == "Windows" else "vramfit"
        sibling = exe_dir / exe_name
        if sibling.is_file():
            return [str(sibling)]
        found = shutil.which(exe_name)
        if found:
            return [found]
        raise FileNotFoundError(
            f"Could not find {exe_name} next to {Path(sys.executable).name}. "
            f"Keep {exe_name} in the same folder as the HUD."
        )
    py_exe = Path(sys.executable)
    if platform.system() == "Windows" and py_exe.name.lower() == "pythonw.exe":
        console_py = py_exe.with_name("python.exe")
        if console_py.is_file():
            return [str(console_py), "-u", "-m", "vramfit.cli"]
    return [sys.executable, "-u", "-m", "vramfit.cli"]


def default_reports_dir() -> Path:
    """Return a guaranteed user-writable directory for HUD-generated benchmark reports."""
    if platform.system() == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        target = base / "vramfit" / "reports"
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
        target = base / "vramfit" / "reports"
    try:
        target.mkdir(parents=True, exist_ok=True)
        return target
    except OSError as exc:
        logger.debug("Default reports dir %s not writable (%s); falling back to temp dir", target, exc)
        fallback = Path(tempfile.gettempdir()) / "vramfit-reports"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def clamp_position(
    x: int,
    y: int,
    win_w: int,
    win_h: int,
    area_x: int,
    area_y: int,
    area_w: int,
    area_h: int,
    margin: int = 8,
) -> tuple[int, int]:
    """Clamp restored window coordinates inside the current visible monitor workarea."""
    safe_w = max(120, win_w)
    safe_h = max(80, win_h)
    max_x = max(area_x + margin, area_x + area_w - safe_w - margin)
    max_y = max(area_y + margin, area_y + area_h - safe_h - margin)
    clamped_x = min(max(x, area_x + margin), max_x)
    clamped_y = min(max(y, area_y + margin), max_y)
    return int(clamped_x), int(clamped_y)


def stop_subprocess_safely(proc: subprocess.Popen[str] | None) -> None:
    """Stop a child benchmark process (and its process tree on Windows) without killing the HUD."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if platform.system() == "Windows":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
                **subprocess_no_window_kwargs(),
            )
            if proc.poll() is None:
                proc.terminate()
        else:
            proc.send_signal(signal.SIGINT)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.debug("Graceful stop failed, falling back to terminate(): %s", exc)
        try:
            proc.terminate()
        except OSError as exc2:
            logger.debug("terminate() also failed: %s", exc2)


def short_gpu_name(name: str) -> str:
    m = re.search(r"\[([^\]]+)\]", name)
    if m:
        inner = m.group(1)
        if "/" in inner:
            inner = inner.split("/")[0].strip()
        return inner
    return name[:26]


def list_json_reports(base_dir: Path | None = None) -> list[Path]:
    dirs: list[Path] = [default_reports_dir()]
    if base_dir is not None:
        roots = [base_dir]
    elif getattr(sys, "frozen", False):
        roots = [Path(sys.executable).resolve().parent]
    else:
        roots = [REPO_DIR]
    for root in roots:
        for d in (root, root / "examples"):
            if d.is_dir() and d not in dirs:
                dirs.append(d)

    seen: set[Path] = set()
    candidates: list[Path] = []
    for d in dirs:
        try:
            for p in d.glob("*.json"):
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    candidates.append(p)
        except OSError as exc:
            logger.debug("Unable to scan report dir %s: %s", d, exc)

    found: list[Path] = []
    for p in sorted(candidates, key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and "results" in d:
                found.append(p)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.debug("Skipping invalid JSON report %s: %s", p, exc)
    return found


def load_hud_config() -> dict[str, Any]:
    try:
        if CONFIG_PATH.is_file():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("Failed loading HUD config %s: %s", CONFIG_PATH, exc)
    return {}


def save_hud_config(cfg: dict[str, Any]) -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.debug("Failed saving HUD config %s: %s", CONFIG_PATH, exc)


def build_bench_env() -> dict[str, str]:
    """Ensure child CLI runs with UTF-8 I/O on Windows and resolves the package from source clones."""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8:replace"
    if not getattr(sys, "frozen", False) and (REPO_DIR / "vramfit" / "__init__.py").is_file():
        existing = env.get("PYTHONPATH", "")
        repo_str = str(REPO_DIR)
        parts = [p for p in existing.split(os.pathsep) if p] if existing else []
        if repo_str not in parts:
            parts.insert(0, repo_str)
            env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def install_desktop_entry(endpoint_url: str) -> Path:
    apps_dir = Path.home() / ".local" / "share" / "applications"
    apps_dir.mkdir(parents=True, exist_ok=True)
    desktop_file = apps_dir / "vramfit.desktop"
    if (REPO_DIR / "vramfit" / "__init__.py").is_file():
        exec_cmd = f"env PYTHONPATH={REPO_DIR} {sys.executable} -m vramfit.hud --url {endpoint_url}"
    else:
        exec_cmd = f"{sys.executable} -m vramfit.hud --url {endpoint_url}"
    logo_svg = REPO_DIR / "assets" / "logo.svg"
    icon_val = str(logo_svg) if logo_svg.is_file() else "utilities-system-monitor"
    content = "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Name=vramfit HUD",
            "GenericName=LLM VRAM & Speed Profiler",
            "Comment=Live local LLM VRAM, thermal, power & context profiling widget",
            f"Exec={exec_cmd}",
            f"Path={Path.home()}",
            f"Icon={icon_val}",
            "Terminal=false",
            "Categories=Development;System;Monitor;",
            "Keywords=llm;vram;gpu;ollama;llama;benchmark;",
            "",
        ]
    )
    desktop_file.write_text(content, encoding="utf-8")
    desktop_file.chmod(0o755)
    return desktop_file


def format_mini_table(results: list[dict[str, Any]], sweet_spot: dict[str, Any] | None = None) -> str:
    lines = ["CTX     PEAK  PREFILL   GEN  STATUS"]
    for r in results:
        c = f"{int(r['context']):<6d}"
        pk = f"{(r['peak_vram_bytes'] / GIB):.1f}G".rjust(5) if r.get("peak_vram_bytes") else "    -"
        pf = f"{r['prefill_tps']:.0f}".rjust(7) if r.get("prefill_tps") else "      -"
        gn = f"{r['gen_tps']:.1f}".rjust(5) if r.get("gen_tps") else "    -"
        st = str(r.get("status") or "-")
        if sweet_spot and r.get("context") == sweet_spot.get("context") and st == "OK":
            st = "OK ★"
        lines.append(f"{c} {pk}  {pf} {gn}  {st}")
    return "\n".join(lines)


def format_mini_table_pango(
    results: list[dict[str, Any]],
    sweet_spot: dict[str, Any] | None = None,
    theme: str = "dark",
) -> str:
    """Color-coded Pango markup table (Dark & Light themes)."""
    is_light = theme == "light"
    c_hdr = "#64748b" if is_light else "#8b949e"
    c_ctx = "#64748b" if is_light else "#8b949e"
    c_pri = "#0f172a" if is_light else "#f3f4f6"
    c_sec = "#64748b" if is_light else "#8b949e"
    c_blue = "#2563eb" if is_light else "#58a6ff"
    c_ok = "#16a34a" if is_light else "#3fb950"
    c_warn = "#d97706" if is_light else "#d29922"
    c_bad = "#dc2626" if is_light else "#f85149"
    c_skip = "#94a3b8" if is_light else "#6e7681"
    c_row_bg = "#f1f5f9" if is_light else "#1b1f26"

    lines = [f"<span foreground='{c_hdr}'>CTX     PEAK  PREFILL   GEN  STATUS</span>"]
    for r in results:
        c = f"{int(r['context']):<6d}"
        pk_gb = (r["peak_vram_bytes"] / GIB) if r.get("peak_vram_bytes") else None
        pk = f"{pk_gb:.1f}G".rjust(5) if pk_gb is not None else "    -"
        pf = f"{r['prefill_tps']:.0f}".rjust(7) if r.get("prefill_tps") else "      -"
        gn = f"{r['gen_tps']:.1f}".rjust(5) if r.get("gen_tps") else "    -"
        st = str(r.get("status") or "-")
        is_sweet = bool(sweet_spot and r.get("context") == sweet_spot.get("context") and st == "OK")

        if is_sweet:
            lines.append(
                f"<span background='{c_row_bg}'>"
                f"<span foreground='{c_pri}'><b>{c}</b></span> "
                f"<span foreground='{c_pri}'><b>{pk}</b></span>  "
                f"<span foreground='{c_pri}'>{pf}</span> "
                f"<span foreground='{c_blue}'><b>{gn}</b></span>  "
                f"<span foreground='{c_ok}'><b>OK ★</b></span>"
                f"</span>"
            )
        elif st == "OK":
            lines.append(
                f"<span foreground='{c_ctx}'>{c}</span> "
                f"<span foreground='{c_pri}'>{pk}</span>  "
                f"<span foreground='{c_sec}'>{pf}</span> "
                f"<span foreground='{c_pri}'>{gn}</span>  "
                f"<span foreground='{c_ok}'><b>OK</b></span>"
            )
        elif st in ("SPILL", "CPU_SPLIT", "CAPPED", "TRUNCATED"):
            lines.append(
                f"<span foreground='{c_ctx}'>{c}</span> "
                f"<span foreground='{c_pri}'>{pk}</span>  "
                f"<span foreground='{c_sec}'>{pf} {gn}</span>  "
                f"<span foreground='{c_warn}'><b>{st}</b></span>"
            )
        elif st == "SKIPPED":
            lines.append(f"<span foreground='{c_skip}'>{c} {pk}  {pf} {gn}  SKIPPED</span>")
        else:
            lines.append(
                f"<span foreground='{c_ctx}'>{c}</span> "
                f"<span foreground='{c_bad}'>{pk}</span>  "
                f"<span foreground='{c_sec}'>{pf} {gn}</span>  "
                f"<span foreground='{c_bad}'><b>{st}</b></span>"
            )
    return "\n".join(lines)


def build_bench_cmd(
    endpoint_url: str,
    model: str,
    preset: str,
    gpu_id: str | None,
    out_dir: Path | None = None,
    gguf_path: str | None = None,
) -> tuple[list[str], Path]:
    label_src = Path(gguf_path).stem if gguf_path else model
    safe_model = re.sub(r"[^a-zA-Z0-9._-]+", "_", label_src).strip("_") or "model"
    target_dir = out_dir if out_dir is not None else default_reports_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"hud_{safe_model}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    cmd = [
        *resolve_cli_invocation(),
        "--jsonl-events",
        "--json",
        str(out_path),
    ]
    if gguf_path:
        cmd.extend(["--model", gguf_path])
    else:
        cmd.extend(["--url", endpoint_url, "--model-name", model])
    if preset == "Find Max" and not gguf_path:
        cmd.extend(["--find-max", "--min-ctx", "4096", "--max-ctx", "65536", "--ctx-step", "2048"])
    else:
        ctx_map = {
            "2K–16K": "2048,4096,8192,16384",
            "4K–32K": "4096,8192,16384,32768",
            "32K–64K": "32768,40960,49152,65536",
            "Find Max": "4096,8192,16384,32768,49152",
        }
        cmd.extend(["--ctx", ctx_map.get(preset, "4096,8192,16384,32768")])
    if gpu_id:
        cmd.extend(["--gpu", gpu_id])
    return cmd, out_path


def _quote_shell_arg(arg: str, is_windows: bool) -> str:
    if not is_windows:
        return shlex.quote(arg)
    if arg and not any(ch.isspace() or ch in '"&|<>^();' for ch in arg):
        return arg
    return '"' + arg.replace('"', '\\"') + '"'


def build_recommended_command(report: dict[str, Any] | None, *, os_name: str | None = None) -> str | None:
    """Build a ready-to-paste launch command from a report's sweet_spot or max_safe entry."""
    if not report:
        return None
    target = report.get("sweet_spot") or report.get("max_safe")
    if not isinstance(target, dict):
        ok_rows = [r for r in (report.get("results") or []) if isinstance(r, dict) and r.get("status") == "OK"]
        if not ok_rows:
            return None
        target = ok_rows[-1]
    ctx = int(target.get("context") or 0)
    if ctx <= 0:
        return None
    model = str(report.get("model") or "model")
    mode = str(report.get("mode") or "external")
    is_win = (os_name or platform.system()) == "Windows"
    quoted = _quote_shell_arg(model, is_win)
    if mode == "managed" or model.lower().endswith(".gguf"):
        kv_k = str(target.get("kv_k") or "f16")
        kv_v = str(target.get("kv_v") or kv_k)
        return f"llama-server -m {quoted} -c {ctx} -np 1 -ngl 99 -ctk {kv_k} -ctv {kv_v} -fa on"
    if is_win:
        return f"$env:OLLAMA_CONTEXT_LENGTH={ctx}; ollama run {quoted}"
    return f"OLLAMA_CONTEXT_LENGTH={ctx} ollama run {quoted}"


def _fmt_proc_mem(vram_bytes: int) -> str:
    if vram_bytes >= GIB:
        return f"{vram_bytes / GIB:.2f}G"
    return f"{vram_bytes / MIB:.0f}M"


def format_vram_processes_text(procs: list[VramProcess]) -> str:
    if not procs:
        return "No active GPU processes detected."
    lines = []
    for p in procs:
        pid_part = f"PID {p.pid:<6d}" if p.pid > 0 else "docker    "
        lines.append(f"{p.name[:20]:<20s} {pid_part} {_fmt_proc_mem(p.vram_bytes):>6s}")
    return "\n".join(lines)


def format_vram_processes_pango(procs: list[VramProcess], theme: str = "dark") -> str:
    is_light = theme == "light"
    c_muted = "#64748b" if is_light else "#6e7681"
    c_name = "#0f172a" if is_light else "#f3f4f6"
    c_blue = "#2563eb" if is_light else "#58a6ff"
    c_sec = "#475569" if is_light else "#8b949e"
    c_bad = "#dc2626" if is_light else "#f85149"
    if not procs:
        return f"<span foreground='{c_muted}'>No active GPU processes detected.</span>"
    lines = []
    for p in procs:
        safe_name = p.name[:19].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        pid_str = f"#{p.pid:<6d}" if p.pid > 0 else "ollama "
        mem_str = _fmt_proc_mem(p.vram_bytes).rjust(6)
        mem_col = c_bad if p.vram_bytes >= 12 * GIB else (c_blue if p.vram_bytes >= 1 * GIB else c_sec)
        lines.append(
            f"<span foreground='{c_name}'>{safe_name:<19s}</span> "
            f"<span foreground='{c_muted}'>{pid_str}</span> "
            f"<span foreground='{mem_col}'><b>{mem_str}</b></span>"
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class AlertStatus:
    level: str = "ok"  # "ok" | "warn" | "crit"
    badge: str = ""
    detail: str = ""


class AlertEvaluator:
    """Tracks live VRAM/GTT spillover & thermal alerts with baseline tracking and notification hysteresis."""

    def __init__(
        self,
        vram_warn_pct: float = 90.0,
        vram_crit_pct: float = 92.0,
        gtt_spike_bytes: int = 512 * MIB,
        temp_warn_c: float = 83.0,
        temp_crit_c: float = 90.0,
        notify_cooldown_sec: float = 60.0,
    ) -> None:
        self.vram_warn_pct = vram_warn_pct
        self.vram_crit_pct = vram_crit_pct
        self.gtt_spike_bytes = gtt_spike_bytes
        self.temp_warn_c = temp_warn_c
        self.temp_crit_c = temp_crit_c
        self.notify_cooldown_sec = notify_cooldown_sec
        self._gtt_baseline: int | None = None
        self._last_notify_ts: float | None = None
        self._last_notified_badge: str = ""
        self._ok_since_ts: float | None = None

    def evaluate(self, snap: GpuSnapshot | None, now: float | None = None) -> tuple[AlertStatus, bool]:
        """Return (AlertStatus, should_send_desktop_notification)."""
        ts = time.monotonic() if now is None else now
        if snap is None or snap.vram_total <= 0:
            return AlertStatus(), False

        pct = (snap.vram_used / snap.vram_total) * 100.0

        # Track idle/low-water GTT baseline so sudden AMD GTT spillover spikes are caught live
        gtt_delta = 0
        if snap.gtt_used is not None:
            if self._gtt_baseline is None:
                self._gtt_baseline = snap.gtt_used
            elif pct < 75.0:
                # Slowly relax baseline toward normal desktop GTT usage
                self._gtt_baseline = min(self._gtt_baseline, snap.gtt_used)
                if snap.gtt_used < self._gtt_baseline + 64 * MIB:
                    self._gtt_baseline = int(self._gtt_baseline * 0.95 + snap.gtt_used * 0.05)
            gtt_delta = max(0, snap.gtt_used - self._gtt_baseline)

        status = AlertStatus()
        if snap.gtt_used is not None and gtt_delta >= self.gtt_spike_bytes and (pct >= 75.0 or snap.gtt_used >= GIB):
            status = AlertStatus(
                level="crit",
                badge="SPILLOVER",
                detail=f"Shared VRAM/GTT spiked +{gtt_delta / GIB:.2f} GB ({snap.gtt_used / GIB:.2f} GB total) at {pct:.1f}% VRAM",
            )
        elif pct >= self.vram_crit_pct:
            status = AlertStatus(
                level="crit",
                badge=f"VRAM {pct:.0f}%",
                detail=f"VRAM usage hit {pct:.1f}% ({snap.vram_used / GIB:.2f}/{snap.vram_total / GIB:.2f} GB)",
            )
        elif snap.temp_c is not None and snap.temp_c >= self.temp_crit_c:
            status = AlertStatus(
                level="crit",
                badge=f"TEMP {snap.temp_c:.0f}°C",
                detail=f"GPU temperature reached {snap.temp_c:.0f}°C",
            )
        elif pct >= self.vram_warn_pct:
            status = AlertStatus(
                level="warn",
                badge=f"VRAM {pct:.0f}%",
                detail=f"VRAM approaching safety threshold ({pct:.1f}%)",
            )
        elif snap.temp_c is not None and snap.temp_c >= self.temp_warn_c:
            status = AlertStatus(
                level="warn",
                badge=f"TEMP {snap.temp_c:.0f}°C",
                detail=f"GPU temperature elevated ({snap.temp_c:.0f}°C)",
            )

        if status.level == "ok":
            if self._ok_since_ts is None:
                self._ok_since_ts = ts
            elif ts - self._ok_since_ts >= 15.0:
                self._last_notified_badge = ""
            return status, False

        self._ok_since_ts = None
        should_notify = False
        cooldown_elapsed = self._last_notify_ts is None or (ts - self._last_notify_ts >= self.notify_cooldown_sec)
        if cooldown_elapsed or (status.level == "crit" and self._last_notified_badge != status.badge):
            should_notify = True
            self._last_notify_ts = ts
            self._last_notified_badge = status.badge
        return status, should_notify


class IdleUnloadTracker:
    """Auto-unloads loaded Ollama models when GPU stays below utilization threshold for timeout_sec."""

    def __init__(self, enabled: bool = False, timeout_sec: int = 120, util_threshold_pct: float = 5.0) -> None:
        self.enabled = enabled
        self.timeout_sec = max(15, int(timeout_sec))
        self.util_threshold_pct = util_threshold_pct
        self._idle_since: float | None = None

    def configure(self, enabled: bool, timeout_sec: int | None = None) -> None:
        self.enabled = enabled
        if timeout_sec is not None:
            self.timeout_sec = max(15, int(timeout_sec))
        if not enabled:
            self._idle_since = None

    def update(
        self,
        now: float,
        has_loaded_models: bool,
        gpu_util_pct: float | None,
        is_benchmark_running: bool = False,
    ) -> tuple[bool, int | None]:
        """Return (should_unload_now, remaining_seconds_or_None)."""
        if not self.enabled or not has_loaded_models or is_benchmark_running:
            self._idle_since = None
            return False, None
        if gpu_util_pct is None or gpu_util_pct >= self.util_threshold_pct:
            self._idle_since = None
            return False, None

        if self._idle_since is None:
            self._idle_since = now
            return False, self.timeout_sec

        elapsed = now - self._idle_since
        remaining = max(0, int(round(self.timeout_sec - elapsed)))
        if elapsed >= self.timeout_sec:
            self._idle_since = None
            return True, 0
        return False, remaining


def send_desktop_notification(title: str, body: str, urgency: str = "normal") -> bool:
    """Send a one-shot Linux desktop notification via notify-send (zero external Python deps)."""
    if platform.system() != "Linux":
        return False
    notify_bin = shutil.which("notify-send")
    if not notify_bin:
        return False
    urg = urgency if urgency in ("low", "normal", "critical") else "normal"
    icon_path = resolve_asset_path("logo.png")
    cmd = [notify_bin, "-u", urg, "-a", "vramfit"]
    if icon_path is not None:
        cmd.extend(["-i", str(icon_path)])
    cmd.extend([title, body])
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError as exc:
        logger.debug("notify-send failed: %s", exc)
        return False


def render_sparkline(points: list[float]) -> str:
    return "".join(SPARK_BLOCKS[min(7, int((max(0.0, min(100.0, p)) / 100.0) * 7.99))] for p in points)
