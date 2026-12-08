"""Shared helpers for the desktop sticky HUD (GTK3 and Tkinter backends)."""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from . import GIB

REPO_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path.home() / ".config" / "vramfit" / "hud.json"
SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def short_gpu_name(name: str) -> str:
    m = re.search(r"\[([^\]]+)\]", name)
    if m:
        inner = m.group(1)
        if "/" in inner:
            inner = inner.split("/")[0].strip()
        return inner
    return name[:26]


def list_json_reports(base_dir: Path | None = None) -> list[Path]:
    root = base_dir or REPO_DIR
    candidates = list(root.glob("*.json"))
    examples_dir = root / "examples"
    if examples_dir.is_dir():
        candidates.extend(examples_dir.glob("*.json"))
    found: list[Path] = []
    for p in sorted(candidates, key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if "results" in d:
                found.append(p)
        except Exception:
            continue
    return found


def load_hud_config() -> dict[str, Any]:
    try:
        if CONFIG_PATH.is_file():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_hud_config(cfg: dict[str, Any]) -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


def install_desktop_entry(endpoint_url: str) -> Path:
    apps_dir = Path.home() / ".local" / "share" / "applications"
    apps_dir.mkdir(parents=True, exist_ok=True)
    desktop_file = apps_dir / "vramfit.desktop"
    exec_cmd = f"{sys.executable} {REPO_DIR / 'hud.py'} --url {endpoint_url}"
    content = "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Name=vramfit HUD",
            "GenericName=LLM VRAM & Speed Profiler",
            "Comment=Live local LLM VRAM, thermal, power & context profiling widget",
            f"Exec={exec_cmd}",
            f"Path={REPO_DIR}",
            "Icon=utilities-system-monitor",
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


def build_bench_cmd(
    endpoint_url: str,
    model: str,
    preset: str,
    gpu_id: str | None,
    out_dir: Path | None = None,
) -> tuple[list[str], Path]:
    safe_model = re.sub(r"[^a-zA-Z0-9._-]+", "_", model).strip("_") or "model"
    out_path = (out_dir or REPO_DIR) / f"hud_{safe_model}_{time.strftime('%H%M%S')}.json"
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
