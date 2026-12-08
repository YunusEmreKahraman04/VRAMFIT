"""Shared helpers for the desktop sticky HUD (GTK3 and Tkinter backends)."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import GIB

logger = logging.getLogger(__name__)

REPO_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path.home() / ".config" / "vramfit" / "hud.json"
SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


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
    """Stop a child benchmark process cleanly across POSIX and Windows without killing the HUD."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if platform.system() == "Windows":
            proc.terminate()
        else:
            proc.send_signal(signal.SIGINT)
    except (OSError, ValueError) as exc:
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
    root = base_dir or REPO_DIR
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
    """Ensure child `python -m vramfit.cli` resolves the package even from uninstalled clones."""
    env = os.environ.copy()
    if (REPO_DIR / "vramfit" / "__init__.py").is_file():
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


def format_mini_table_pango(results: list[dict[str, Any]], sweet_spot: dict[str, Any] | None = None) -> str:
    """Color-coded Pango markup table following the Stitch Obsidian Telemetry palette."""
    lines = ["<span foreground='#64748b'>CTX     PEAK  PREFILL   GEN  STATUS</span>"]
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
                f"<span foreground='#fbbf24'><b>{c}</b></span> "
                f"<span foreground='#f8fafc'>{pk}</span>  "
                f"<span foreground='#f8fafc'>{pf}</span> "
                f"<span foreground='#00e5ff'><b>{gn}</b></span>  "
                f"<span foreground='#fbbf24'><b>OK ★</b></span>"
            )
        elif st == "OK":
            lines.append(
                f"<span foreground='#cbd5e1'>{c} {pk}  {pf} {gn}</span>  "
                f"<span foreground='#10b981'><b>OK</b></span>"
            )
        elif st in ("SPILL", "CPU_SPLIT", "CAPPED", "TRUNCATED"):
            lines.append(
                f"<span foreground='#cbd5e1'>{c}</span> "
                f"<span foreground='#f59e0b'>{pk}</span>  "
                f"<span foreground='#94a3b8'>{pf} {gn}</span>  "
                f"<span foreground='#f59e0b'><b>{st}</b></span>"
            )
        elif st == "SKIPPED":
            lines.append(f"<span foreground='#475569'>{c} {pk}  {pf} {gn}  SKIPPED</span>")
        else:
            lines.append(
                f"<span foreground='#cbd5e1'>{c}</span> "
                f"<span foreground='#ef4444'>{pk}</span>  "
                f"<span foreground='#94a3b8'>{pf} {gn}</span>  "
                f"<span foreground='#ef4444'><b>{st}</b></span>"
            )
    return "\n".join(lines)


def build_bench_cmd(
    endpoint_url: str,
    model: str,
    preset: str,
    gpu_id: str | None,
    out_dir: Path | None = None,
) -> tuple[list[str], Path]:
    safe_model = re.sub(r"[^a-zA-Z0-9._-]+", "_", model).strip("_") or "model"
    target_dir = out_dir if out_dir is not None else default_reports_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"hud_{safe_model}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    cmd = [
        sys.executable,
        "-u",
        "-m",
        "vramfit.cli",
        "--url",
        endpoint_url,
        "--model-name",
        model,
        "--jsonl-events",
        "--json",
        str(out_path),
    ]
    if preset == "Find Max":
        cmd.extend(["--find-max", "--min-ctx", "4096", "--max-ctx", "65536", "--ctx-step", "2048"])
    else:
        ctx_map = {
            "2K–16K": "2048,4096,8192,16384",
            "4K–32K": "4096,8192,16384,32768",
            "32K–64K": "32768,40960,49152,65536",
        }
        cmd.extend(["--ctx", ctx_map.get(preset, "4096,8192,16384,32768")])
    if gpu_id:
        cmd.extend(["--gpu", gpu_id])
    return cmd, out_path


def render_sparkline(points: list[float]) -> str:
    return "".join(SPARK_BLOCKS[min(7, int((max(0.0, min(100.0, p)) / 100.0) * 7.99))] for p in points)
