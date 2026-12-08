#!/usr/bin/env python3
"""
vramfit HUD v0.2 — Masaüstü yapışkan not (sticky widget) tarzı hafif GTK3 performans arayüzü.

Özellikler:
  - Çift konturlu koyu cam tasarım, sürüklenebilir, üstte tut (Pin), şeffaflık (◐), sol/sağ köşe
  - Canlı GPU VRAM barı, sparkline, AMD GTT / Sistem RAM + Canlı Sıcaklık (°C) / Güç (W) / GPU (%)
  - Ollama canlı yüklü model + GPU/CPU bölünme uyarısı + tek tıkla ⏏ VRAM Boşalt
  - Tek tıkla 📋 MD (Reddit/GitHub Markdown raporu panoya kopyala)
  - Konum ve tercih hatırlama (~/.config/vramfit/hud.json) + --install-desktop uygulama kısayolu

Kullanım:
  python3 hud.py
  python3 hud.py --install-desktop
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# GNOME Wayland'da sağ üste konumlandırma ve "Üstte Tut" (always-on-top) için XWayland tercih et
if os.environ.get("DISPLAY") and "GDK_BACKEND" not in os.environ:
    os.environ["GDK_BACKEND"] = "x11"

import gi  # type: ignore[import-untyped]

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # type: ignore[import-untyped]

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import bench  # noqa: E402

GIB = bench.GIB
CONFIG_PATH = Path.home() / ".config" / "vramfit" / "hud.json"

CSS = b"""
window.hud-win {
    background-color: transparent;
}
.hud-frame {
    margin: 7px;
    background-color: rgba(10, 14, 24, 0.80);
    border: 1.5px solid rgba(5, 8, 15, 0.96);
    border-radius: 13px;
    box-shadow:
        inset 0 0 0 1px rgba(148, 163, 184, 0.28),
        0 0 0 1px rgba(0, 0, 0, 0.85),
        0 4px 12px rgba(0, 0, 0, 0.58);
}
.hud-frame.alpha-light {
    background-color: rgba(10, 14, 24, 0.66);
}
.hud-frame.alpha-solid {
    background-color: rgba(10, 14, 24, 0.94);
}
.hud-root {
    padding: 10px 12px 11px 12px;
}
label {
    color: #f1f5f9;
    font-family: "Ubuntu", "Cantarell", "DejaVu Sans", sans-serif;
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.92);
}
.mono {
    font-family: "Ubuntu Mono", "DejaVu Sans Mono", monospace;
}
.title-lbl {
    font-weight: 700;
    font-size: 11.5px;
    color: #38bdf8;
    letter-spacing: 0.6px;
}
.status-idle { color: #4ade80; font-size: 11px; font-weight: 700; }
.status-run  { color: #fbbf24; font-size: 11px; font-weight: 700; }
.status-err  { color: #f87171; font-size: 11px; font-weight: 700; }
.muted {
    color: #cbd5e1;
    font-size: 10.5px;
}
.sensor-lbl {
    color: #7dd3fc;
    font-size: 10.5px;
    font-weight: 600;
}
.loaded-box {
    background-color: rgba(5, 9, 17, 0.62);
    border: 1px solid rgba(56, 189, 248, 0.24);
    border-radius: 7px;
    padding: 3px 7px;
}
.loaded-ok   { color: #86efac; font-size: 10.5px; font-weight: 600; }
.loaded-warn { color: #fcd34d; font-size: 10.5px; font-weight: 700; }
.loaded-none { color: #94a3b8; font-size: 10.5px; }
.metric-val {
    color: #ffffff;
    font-weight: 700;
    font-size: 12.5px;
}
.metric-key {
    color: #94a3b8;
    font-size: 9.5px;
}
.stat-box {
    background-color: rgba(5, 9, 17, 0.68);
    border: 1px solid rgba(148, 163, 184, 0.22);
    border-radius: 8px;
    padding: 5px 6px;
}
.sweet-lbl {
    color: #fde047;
    font-weight: 700;
    font-size: 11px;
}
.icon-btn {
    background-color: rgba(5, 9, 17, 0.55);
    background-image: none;
    border: 1px solid rgba(148, 163, 184, 0.30);
    border-radius: 6px;
    color: #e2e8f0;
    padding: 1px 6px;
    min-height: 20px;
    min-width: 22px;
    font-size: 11px;
}
.icon-btn:hover {
    border-color: #38bdf8;
    color: #ffffff;
    background-color: rgba(56, 189, 248, 0.22);
}
.icon-btn.pinned {
    border-color: #38bdf8;
    color: #38bdf8;
    background-color: rgba(56, 189, 248, 0.20);
}
.eject-btn:hover {
    border-color: #f59e0b;
    color: #fde68a;
    background-color: rgba(245, 158, 11, 0.22);
}
.close-btn:hover {
    border-color: #ef4444;
    color: #fca5a5;
    background-color: rgba(239, 68, 68, 0.24);
}
.action-btn {
    background-image: none;
    background-color: #38bdf8;
    color: #06131f;
    border: 1px solid rgba(0, 0, 0, 0.55);
    border-radius: 7px;
    font-weight: 700;
    font-size: 11.5px;
    padding: 4px 10px;
    min-height: 26px;
}
.action-btn:hover {
    background-color: #7dd3fc;
}
.stop-btn {
    background-image: none;
    background-color: rgba(239, 68, 68, 0.28);
    color: #fecaca;
    border: 1px solid rgba(239, 68, 68, 0.65);
    border-radius: 7px;
    font-weight: 700;
    font-size: 11.5px;
    padding: 4px 10px;
    min-height: 26px;
}
.drawer {
    border-top: 1px solid rgba(148, 163, 184, 0.28);
    padding-top: 8px;
    margin-top: 6px;
}
.results-box {
    background-color: rgba(5, 8, 15, 0.84);
    border: 1px solid rgba(148, 163, 184, 0.24);
    border-radius: 7px;
    padding: 6px 8px;
    font-size: 10.5px;
    color: #e2e8f0;
}
combobox button {
    background-image: none;
    background-color: rgba(12, 18, 30, 0.90);
    color: #f1f5f9;
    border: 1px solid rgba(148, 163, 184, 0.30);
    border-radius: 6px;
    padding: 2px 6px;
    min-height: 24px;
    font-size: 11px;
}
progressbar trough {
    background-color: rgba(5, 9, 17, 0.78);
    border: 1px solid rgba(148, 163, 184, 0.24);
    border-radius: 5px;
    min-height: 8px;
}
progressbar progress {
    border: none;
    border-radius: 5px;
    min-height: 8px;
}
progressbar.bar-ok progress   { background-color: #22c55e; }
progressbar.bar-warn progress { background-color: #f59e0b; }
progressbar.bar-bad progress  { background-color: #ef4444; }
.spark-lbl {
    color: #38bdf8;
    background-color: rgba(5, 9, 17, 0.62);
    border: 1px solid rgba(148, 163, 184, 0.16);
    border-radius: 6px;
    padding: 2px 6px;
    font-size: 11px;
    letter-spacing: 0.5px;
}
"""


def short_gpu_name(name: str) -> str:
    m = re.search(r"\[([^\]]+)\]", name)
    if m:
        inner = m.group(1)
        if "/" in inner:
            inner = inner.split("/")[0].strip()
        return inner
    return name[:26]


def list_json_reports() -> list[Path]:
    found: list[Path] = []
    candidates = list(BASE_DIR.glob("*.json"))
    examples_dir = BASE_DIR / "examples"
    if examples_dir.is_dir():
        candidates.extend(examples_dir.glob("*.json"))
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
    exec_cmd = f"{sys.executable} {BASE_DIR / 'hud.py'} --url {endpoint_url}"
    content = "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Name=vramfit HUD",
            "GenericName=LLM VRAM & Speed Profiler",
            "Comment=Yerel LLM canlı VRAM, sıcaklık, güç ve bağlam profilleme widget'ı",
            f"Exec={exec_cmd}",
            f"Path={BASE_DIR}",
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


class VramBarWidget(Gtk.ProgressBar):
    """Saf GTK3 ProgressBar (python3-gi-cairo gerektirmez, yeşil -> sarı -> kırmızı)."""

    def __init__(self) -> None:
        super().__init__()
        self.set_show_text(False)
        self.get_style_context().add_class("bar-ok")

    def set_value(self, pct: float) -> None:
        pct = max(0.0, min(100.0, pct))
        self.set_fraction(pct / 100.0)
        ctx = self.get_style_context()
        for cls in ("bar-ok", "bar-warn", "bar-bad"):
            ctx.remove_class(cls)
        if pct >= 90.0:
            ctx.add_class("bar-bad")
        elif pct >= 75.0:
            ctx.add_class("bar-warn")
        else:
            ctx.add_class("bar-ok")


class SparklineWidget(Gtk.Label):
    """Son 36 örnek için sıfır-cairo Unicode canlı VRAM sparkline şeridi."""

    _BLOCKS = "▁▂▃▄▅▆▇█"

    def __init__(self) -> None:
        super().__init__(label="▁" * 36, xalign=0)
        self.points: collections.deque[float] = collections.deque([0.0] * 36, maxlen=36)
        self.get_style_context().add_class("mono")
        self.get_style_context().add_class("spark-lbl")

    def push(self, pct: float) -> None:
        self.points.append(max(0.0, min(100.0, pct)))
        chars = [self._BLOCKS[min(7, int((p / 100.0) * 7.99))] for p in self.points]
        self.set_text("".join(chars))


class VramfitHudWindow(Gtk.Window):
    def __init__(self, endpoint_url: str, gpu_selector: str | None) -> None:
        super().__init__(title="vramfit HUD")
        self.endpoint_url = endpoint_url.rstrip("/")
        self.gpus = bench.discover_gpus()
        self.gpu = bench.select_gpu(self.gpus, gpu_selector)

        saved = load_hud_config()
        self.pinned: bool = bool(saved.get("pinned", True))
        self.expanded: bool = bool(saved.get("expanded", False))
        self.alpha_mode: int = int(saved.get("alpha_mode", 0)) % 3
        self.saved_pos: tuple[int, int] | None = (
            (int(saved["x"]), int(saved["y"])) if ("x" in saved and "y" in saved) else None
        )
        self._save_timer_id: int | None = None

        self.running_proc: subprocess.Popen[str] | None = None
        self.run_state = "idle"
        self.current_step = ""
        self.latest_metric: dict[str, Any] = {}
        self.active_report: dict[str, Any] | None = None
        self.report_paths: list[Path] = []
        self.loaded_models: list[dict[str, Any]] = []
        self._alive = True
        self.lock = threading.Lock()

        # Pencere stili — yapışkan not / yüzen HUD
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_keep_above(self.pinned)
        self.set_skip_taskbar_hint(False)
        self.set_default_size(322, 10)
        self.set_app_paintable(True)
        visual = self.get_screen().get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        self.get_style_context().add_class("hud-win")

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.connect("button-press-event", self._on_drag_press)
        self.connect("configure-event", self._on_configure)
        self.connect("destroy", self._on_destroy)

        self._build_ui()
        self._apply_alpha_class()
        self._load_reports_and_latest()
        self._refresh_models_async()

        self.show_all()
        self.drawer_box.set_visible(self.expanded)
        self.btn_expand.set_label("▴" if self.expanded else "▾")
        self.btn_stop.set_visible(False)
        if self.saved_pos is not None:
            GLib.idle_add(self._restore_position)
        else:
            GLib.idle_add(self._snap_corner, "right")

        # 500 ms canlı GPU/RAM döngüsü + arka planda 2s Ollama /api/ps döngüsü
        self._tick()
        GLib.timeout_add(500, self._tick)
        threading.Thread(target=self._ollama_ps_loop, daemon=True).start()

    def _build_ui(self) -> None:
        self.frame_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.frame_box.get_style_context().add_class("hud-frame")
        self.add(self.frame_box)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        root.get_style_context().add_class("hud-root")
        root.set_size_request(316, -1)
        self.frame_box.pack_start(root, True, True, 0)

        # === ÜST BAR ===
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self.lbl_title = Gtk.Label(label="VRAMFIT")
        self.lbl_title.get_style_context().add_class("title-lbl")
        self.lbl_status = Gtk.Label(label="● CANLI")
        self.lbl_status.get_style_context().add_class("status-idle")
        top.pack_start(self.lbl_title, False, False, 0)
        top.pack_start(self.lbl_status, False, False, 4)

        top.pack_start(Gtk.Box(), True, True, 0)

        self.btn_alpha = self._icon_btn("◐", "Şeffaflık (%80 / %66 / %94)", self._cycle_alpha)
        self.btn_left = self._icon_btn("◧", "Sol üste yasla", lambda *_: self._snap_corner("left"))
        self.btn_right = self._icon_btn("◨", "Sağ üste yasla", lambda *_: self._snap_corner("right"))
        self.btn_pin = self._icon_btn("📌", "Her zaman üstte tut", self._toggle_pin)
        if self.pinned:
            self.btn_pin.get_style_context().add_class("pinned")
        self.btn_expand = self._icon_btn("▾", "Test ve sonuç çekmecesini aç/kapat", self._toggle_drawer)
        btn_close = self._icon_btn("✕", "Kapat", lambda *_: self.destroy())
        btn_close.get_style_context().add_class("close-btn")

        for b in (self.btn_alpha, self.btn_left, self.btn_right, self.btn_pin, self.btn_expand, btn_close):
            top.pack_start(b, False, False, 0)
        root.pack_start(top, False, False, 0)

        # === GPU ADI + CANLI SICAKLIK / WATT / GPU% ===
        gpu_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        gpu_txt = f"{short_gpu_name(self.gpu.name)} · {self.gpu.vram_total / GIB:.0f}G" if self.gpu else "GPU yok"
        self.lbl_gpu = Gtk.Label(label=gpu_txt, xalign=0)
        self.lbl_gpu.get_style_context().add_class("muted")
        self.lbl_sensors = Gtk.Label(label="", xalign=1)
        self.lbl_sensors.get_style_context().add_class("sensor-lbl")
        self.lbl_sensors.get_style_context().add_class("mono")
        gpu_row.pack_start(self.lbl_gpu, True, True, 0)
        gpu_row.pack_end(self.lbl_sensors, False, False, 0)
        root.pack_start(gpu_row, False, False, 0)

        # === VRAM BARI ===
        vram_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        l_v = Gtk.Label(label="VRAM", xalign=0)
        l_v.get_style_context().add_class("muted")
        self.lbl_vram = Gtk.Label(label="-", xalign=1)
        self.lbl_vram.get_style_context().add_class("mono")
        vram_row.pack_start(l_v, False, False, 0)
        vram_row.pack_end(self.lbl_vram, False, False, 0)
        root.pack_start(vram_row, False, False, 0)

        self.vram_bar = VramBarWidget()
        root.pack_start(self.vram_bar, False, False, 0)

        # === SPARKLINE ===
        self.spark = SparklineWidget()
        root.pack_start(self.spark, False, False, 0)

        # === GTT & RAM SATIRI ===
        self.lbl_mem2 = Gtk.Label(label="GTT: -  |  RAM: -", xalign=0)
        self.lbl_mem2.get_style_context().add_class("muted")
        self.lbl_mem2.get_style_context().add_class("mono")
        root.pack_start(self.lbl_mem2, False, False, 0)

        # === OLLAMA CANLI YÜKLÜ MODEL + TEK TIKLA ⏏ VRAM BOŞALT ===
        loaded_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        loaded_row.get_style_context().add_class("loaded-box")
        self.lbl_loaded = Gtk.Label(label="Ollama: kontrol ediliyor...", xalign=0)
        self.lbl_loaded.get_style_context().add_class("loaded-none")
        self.lbl_loaded.get_style_context().add_class("mono")
        self.lbl_loaded.set_ellipsize(3)  # PANGO_ELLIPSIZE_END
        self.btn_eject = self._icon_btn("⏏", "Yüklü Ollama modellerini VRAM'den boşalt", self._on_eject_models)
        self.btn_eject.get_style_context().add_class("eject-btn")
        self.btn_eject.set_sensitive(False)
        loaded_row.pack_start(self.lbl_loaded, True, True, 0)
        loaded_row.pack_end(self.btn_eject, False, False, 0)
        root.pack_start(loaded_row, False, False, 1)

        # === 3'LÜ PERFORMANS METRİK KUTUSU ===
        grid = Gtk.Grid(column_homogeneous=True, column_spacing=6)
        self.val_prefill = self._make_stat_box(grid, 0, "PREFILL")
        self.val_gen = self._make_stat_box(grid, 1, "GEN")
        self.val_peak = self._make_stat_box(grid, 2, "PEAK")
        root.pack_start(grid, False, False, 1)

        # === SWEET SPOT + ADIM SATIRI ===
        foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self.lbl_sweet = Gtk.Label(label="★ Rapor bekleniyor", xalign=0)
        self.lbl_sweet.get_style_context().add_class("sweet-lbl")
        self.lbl_step = Gtk.Label(label="", xalign=1)
        self.lbl_step.get_style_context().add_class("muted")
        self.lbl_step.get_style_context().add_class("mono")
        foot.pack_start(self.lbl_sweet, True, True, 0)
        foot.pack_end(self.lbl_step, False, False, 0)
        root.pack_start(foot, False, False, 0)

        # === GENİŞLETİLEBİLİR ÇEKMECE (Hızlı Test + Raporlar + 📋 MD Kopyala) ===
        self.drawer_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.drawer_box.get_style_context().add_class("drawer")

        row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.cmb_model = Gtk.ComboBoxText()
        self.cmb_model.set_hexpand(True)
        self.cmb_preset = Gtk.ComboBoxText()
        for label in ("4K–32K", "2K–16K", "32K–64K", "Find Max"):
            self.cmb_preset.append_text(label)
        self.cmb_preset.set_active(0)
        row1.pack_start(self.cmb_model, True, True, 0)
        row1.pack_start(self.cmb_preset, False, False, 0)
        self.drawer_box.pack_start(row1, False, False, 0)

        row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.btn_start = Gtk.Button(label="▶ Test")
        self.btn_start.get_style_context().add_class("action-btn")
        self.btn_start.connect("clicked", self._on_start_bench)
        self.btn_stop = Gtk.Button(label="■ Dur")
        self.btn_stop.get_style_context().add_class("stop-btn")
        self.btn_stop.connect("clicked", self._on_stop_bench)
        self.cmb_report = Gtk.ComboBoxText()
        self.cmb_report.set_hexpand(True)
        self.cmb_report.connect("changed", self._on_report_selected)
        self.btn_md = self._icon_btn("📋 MD", "Aktif raporu Reddit/GitHub Markdown olarak panoya kopyala", self._on_copy_markdown)

        row2.pack_start(self.btn_start, False, False, 0)
        row2.pack_start(self.btn_stop, False, False, 0)
        row2.pack_start(self.cmb_report, True, True, 0)
        row2.pack_start(self.btn_md, False, False, 0)
        self.drawer_box.pack_start(row2, False, False, 0)

        self.lbl_table = Gtk.Label(label="Henüz ölçüm yok.", xalign=0, yalign=0)
        self.lbl_table.get_style_context().add_class("mono")
        self.lbl_table.get_style_context().add_class("results-box")
        self.lbl_table.set_selectable(True)
        self.drawer_box.pack_start(self.lbl_table, False, False, 0)

        root.pack_start(self.drawer_box, False, False, 0)

    def _icon_btn(self, text: str, tooltip: str, cb: Any) -> Gtk.Button:
        b = Gtk.Button(label=text)
        b.set_tooltip_text(tooltip)
        b.set_can_focus(False)
        b.get_style_context().add_class("icon-btn")
        b.connect("clicked", cb)
        return b

    def _make_stat_box(self, grid: Gtk.Grid, col: int, title: str) -> Gtk.Label:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        box.get_style_context().add_class("stat-box")
        k = Gtk.Label(label=title, xalign=0)
        k.get_style_context().add_class("metric-key")
        v = Gtk.Label(label="-", xalign=0)
        v.get_style_context().add_class("metric-val")
        v.get_style_context().add_class("mono")
        box.pack_start(k, False, False, 0)
        box.pack_start(v, False, False, 0)
        grid.attach(box, col, 0, 1, 1)
        return v

    # === KONUM & TERCİH KALICILIĞI ===
    def _persist_now(self) -> bool:
        self._save_timer_id = None
        x, y = self.get_position()
        save_hud_config(
            {
                "x": x,
                "y": y,
                "pinned": self.pinned,
                "alpha_mode": self.alpha_mode,
                "expanded": self.expanded,
            }
        )
        return False

    def _schedule_persist(self) -> None:
        if self._save_timer_id is not None:
            GLib.source_remove(self._save_timer_id)
        self._save_timer_id = GLib.timeout_add(450, self._persist_now)

    def _on_configure(self, *_args: Any) -> bool:
        self._schedule_persist()
        return False

    def _restore_position(self) -> bool:
        if self.saved_pos is not None:
            self.move(self.saved_pos[0], self.saved_pos[1])
        return False

    # === SÜRÜKLEME, KÖŞEYE YASLAMA, ŞEFFAFLIK, ÜSTTE TUT ===
    def _on_drag_press(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if event.button == 1:
            self.begin_move_drag(event.button, int(event.x_root), int(event.y_root), event.time)
            return True
        return False

    def _snap_corner(self, side: str) -> bool:
        display = Gdk.Display.get_default()
        if display is None:
            return False
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        if monitor is None:
            return False
        geo = monitor.get_workarea()
        win_w, _win_h = self.get_size()
        margin = 14
        x = geo.x + margin if side == "left" else geo.x + geo.width - max(win_w, 330) - margin
        y = geo.y + margin
        self.move(x, y)
        self._schedule_persist()
        return False

    def _apply_alpha_class(self) -> None:
        ctx = self.frame_box.get_style_context()
        ctx.remove_class("alpha-light")
        ctx.remove_class("alpha-solid")
        if self.alpha_mode == 1:
            ctx.add_class("alpha-light")
        elif self.alpha_mode == 2:
            ctx.add_class("alpha-solid")

    def _cycle_alpha(self, *_args: Any) -> None:
        self.alpha_mode = (self.alpha_mode + 1) % 3
        self._apply_alpha_class()
        self._schedule_persist()

    def _toggle_pin(self, *_args: Any) -> None:
        self.pinned = not self.pinned
        self.set_keep_above(self.pinned)
        ctx = self.btn_pin.get_style_context()
        if self.pinned:
            ctx.add_class("pinned")
        else:
            ctx.remove_class("pinned")
        self._schedule_persist()

    def _toggle_drawer(self, *_args: Any) -> None:
        self.expanded = not self.expanded
        self.drawer_box.set_visible(self.expanded)
        self.btn_expand.set_label("▴" if self.expanded else "▾")
        self.resize(322, 10)
        self._schedule_persist()

    # === OLLAMA /api/ps ARKA PLAN TAKİBİ & TEK TIKLA BOŞALTMA ===
    def _ollama_ps_loop(self) -> None:
        while self._alive:
            models = bench.query_ollama_ps(self.endpoint_url, timeout=2.0)
            with self.lock:
                self.loaded_models = models
            GLib.idle_add(self._render_loaded_models, models)
            time.sleep(2.0)

    def _render_loaded_models(self, models: list[dict[str, Any]]) -> bool:
        ctx = self.lbl_loaded.get_style_context()
        for c in ("loaded-ok", "loaded-warn", "loaded-none"):
            ctx.remove_class(c)

        if not models:
            self.lbl_loaded.set_text("VRAM boşta (yüklü Ollama modeli yok)")
            ctx.add_class("loaded-none")
            self.btn_eject.set_sensitive(False)
            return False

        m = models[0]
        extra = f" +{len(models) - 1}" if len(models) > 1 else ""
        gb = m["size_vram_bytes"] / GIB
        gpu_pct = m["gpu_pct"]
        if gpu_pct < 98.0:
            self.lbl_loaded.set_text(f"⚠ {m['name']}{extra} · %{gpu_pct:.0f} GPU ({gb:.1f}G)")
            ctx.add_class("loaded-warn")
        else:
            self.lbl_loaded.set_text(f"● {m['name']}{extra} · %100 GPU ({gb:.1f}G)")
            ctx.add_class("loaded-ok")
        self.btn_eject.set_sensitive(True)
        return False

    def _on_eject_models(self, *_args: Any) -> None:
        with self.lock:
            names = [m["name"] for m in self.loaded_models if m.get("name")]
        if not names:
            return
        self.btn_eject.set_sensitive(False)
        self.lbl_loaded.set_text("VRAM boşaltılıyor...")

        def worker() -> None:
            for name in names:
                bench.unload_ollama_model(self.endpoint_url, name)
            time.sleep(0.4)
            models = bench.query_ollama_ps(self.endpoint_url, timeout=2.0)
            with self.lock:
                self.loaded_models = models
            GLib.idle_add(self._render_loaded_models, models)

        threading.Thread(target=worker, daemon=True).start()

    # === MARKDOWN PANOYA KOPYALA ===
    def _on_copy_markdown(self, *_args: Any) -> None:
        if not self.active_report:
            return
        md = bench.format_markdown_report(self.active_report)
        cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        cb.set_text(md, -1)
        cb.store()
        self.btn_md.set_label("✓ MD")
        GLib.timeout_add(1500, lambda: (self.btn_md.set_label("📋 MD"), False)[1])

    # === MODEL & RAPOR YÜKLEME ===
    def _refresh_models_async(self) -> None:
        def worker() -> None:
            models: list[str] = []
            try:
                status, data = bench._http_json_get(f"{self.endpoint_url}/v1/models", timeout=3.0)
                if status == 200 and isinstance(data, dict):
                    for item in data.get("data") or []:
                        if isinstance(item, dict) and item.get("id"):
                            models.append(str(item["id"]))
            except Exception:
                pass
            GLib.idle_add(self._populate_models, models)

        threading.Thread(target=worker, daemon=True).start()

    def _populate_models(self, models: list[str]) -> bool:
        self.cmb_model.remove_all()
        if not models:
            self.cmb_model.append_text("qwen3:14b")
            self.cmb_model.set_active(0)
            return False
        active_idx = 0
        for i, m in enumerate(models):
            self.cmb_model.append_text(m)
            if "qwen3:14b" in m:
                active_idx = i
        self.cmb_model.set_active(active_idx)
        return False

    def _load_reports_and_latest(self, select_name: str | None = None) -> None:
        self.report_paths = list_json_reports()
        self.cmb_report.handler_block_by_func(self._on_report_selected)
        self.cmb_report.remove_all()
        sel_idx = 0
        for i, p in enumerate(self.report_paths):
            self.cmb_report.append_text(p.name)
            if select_name and p.name == select_name:
                sel_idx = i
        if self.report_paths:
            self.cmb_report.set_active(sel_idx)
            self._apply_report_file(self.report_paths[sel_idx])
        self.cmb_report.handler_unblock_by_func(self._on_report_selected)

    def _on_report_selected(self, combo: Gtk.ComboBoxText) -> None:
        idx = combo.get_active()
        if 0 <= idx < len(self.report_paths):
            self._apply_report_file(self.report_paths[idx])

    def _apply_report_file(self, path: Path) -> None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        self.active_report = data
        sw = data.get("sweet_spot")
        results = data.get("results") or []
        ok_rows = [r for r in results if r.get("status") == "OK"]
        ref = sw or (ok_rows[-1] if ok_rows else None)

        if ref:
            self.val_prefill.set_text(bench.fmt_tps(ref.get("prefill_tps")))
            self.val_gen.set_text(bench.fmt_tps(ref.get("gen_tps")))
            self.val_peak.set_text(bench.fmt_gb(ref.get("peak_vram_bytes")))
        if sw:
            self.lbl_sweet.set_text(f"★ Sweet: ctx={sw['context']} · {bench.fmt_tps(sw.get('gen_tps'))}")
        else:
            self.lbl_sweet.set_text("★ Sweet Spot yok")

        lines = ["CTX    PEAK    PREFILL   GEN     DURUM"]
        for r in results:
            c = f"{r['context']:<6d}"
            pk = f"{(r['peak_vram_bytes']/GIB):.1f}G".rjust(5) if r.get("peak_vram_bytes") else "    -"
            pf = f"{r['prefill_tps']:.0f}".rjust(7) if r.get("prefill_tps") else "      -"
            gn = f"{r['gen_tps']:.1f}".rjust(5) if r.get("gen_tps") else "    -"
            st = r.get("status", "-")
            if sw and r.get("context") == sw.get("context") and st == "OK":
                st = "OK ★"
            lines.append(f"{c} {pk}  {pf}  {gn}  {st}")
        self.lbl_table.set_text("\n".join(lines))

    # === BENCHMARK ÇALIŞTIR / DURDUR ===
    def _on_start_bench(self, *_args: Any) -> None:
        if self.running_proc is not None and self.running_proc.poll() is None:
            return
        model = self.cmb_model.get_active_text() or "qwen3:14b"
        preset = self.cmb_preset.get_active_text() or "4K–32K"
        safe_model = re.sub(r"[^a-zA-Z0-9._-]+", "_", model).strip("_") or "model"
        out_name = f"hud_{safe_model}_{time.strftime('%H%M%S')}.json"
        out_path = BASE_DIR / out_name

        cmd = [
            sys.executable,
            "-u",
            str(BASE_DIR / "bench.py"),
            "--url",
            self.endpoint_url,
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

        if self.gpu is not None:
            cmd.extend(["--gpu", self.gpu.id])

        self.run_state = "running"
        self.current_step = "Başlatılıyor..."
        self.btn_start.set_visible(False)
        self.btn_stop.set_visible(True)
        self.lbl_table.set_text(f"Test başladı: {model} ({preset})\n...")

        self.running_proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1
        )
        threading.Thread(target=self._watch_bench, args=(self.running_proc, out_path), daemon=True).start()

    def _watch_bench(self, proc: subprocess.Popen[str], out_path: Path) -> None:
        """bench.py --jsonl-events akışını regex olmadan doğrudan JSON olarak okur."""
        assert proc.stdout is not None
        live_lines = ["CTX    PEAK    PREFILL   GEN     DURUM"]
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
                ctx = ev.get("ctx")
                with self.lock:
                    self.current_step = f"ctx={ctx}"
            elif etype == "step_done" and isinstance(ev.get("result"), dict):
                r = ev["result"]
                ctx = int(r.get("context") or 0)
                st = str(r.get("status") or "-")
                pk_b = r.get("peak_vram_bytes")
                pf = r.get("prefill_tps")
                gn = r.get("gen_tps")
                with self.lock:
                    self.latest_metric = {
                        "prefill": bench.fmt_tps(pf),
                        "gen": bench.fmt_tps(gn),
                        "peak": bench.fmt_gb(pk_b),
                    }
                pk_s = f"{(pk_b / GIB):.1f}G".rjust(5) if pk_b else "    -"
                pf_s = f"{pf:.0f}".rjust(7) if pf else "      -"
                gn_s = f"{gn:.1f}".rjust(5) if gn else "    -"
                live_lines.append(f"{ctx:<6d} {pk_s}  {pf_s}  {gn_s}  {st}")
                text_copy = "\n".join(live_lines)
                GLib.idle_add(self.lbl_table.set_text, text_copy)

        rc = proc.wait()
        GLib.idle_add(self._on_bench_finished, rc, out_path)

    def _on_bench_finished(self, rc: int, out_path: Path) -> bool:
        self.running_proc = None
        self.run_state = "idle" if rc == 0 else "error"
        self.current_step = ""
        self.btn_start.set_visible(True)
        self.btn_stop.set_visible(False)
        if out_path.is_file():
            self._load_reports_and_latest(select_name=out_path.name)
        return False

    def _on_stop_bench(self, *_args: Any) -> None:
        if self.running_proc is not None and self.running_proc.poll() is None:
            try:
                self.running_proc.send_signal(signal.SIGINT)
            except Exception:
                self.running_proc.terminate()

    # === 500ms CANLI TELEMETRİ DÖNGÜSÜ ===
    def _tick(self) -> bool:
        gpu_snap = self.gpu.read() if self.gpu else None
        ram_snap = bench.read_ram_snapshot()

        if gpu_snap is not None and gpu_snap.vram_total > 0:
            pct = (gpu_snap.vram_used / gpu_snap.vram_total) * 100.0
            self.lbl_vram.set_text(
                f"{gpu_snap.vram_used / GIB:.2f} / {gpu_snap.vram_total / GIB:.2f} GB ({pct:.1f}%)"
            )
            self.vram_bar.set_value(pct)
            self.spark.push(pct)

            sens = []
            if gpu_snap.temp_c is not None:
                sens.append(f"{gpu_snap.temp_c:.0f}°C")
            if gpu_snap.power_w is not None:
                sens.append(f"{gpu_snap.power_w:.0f}W")
            if gpu_snap.gpu_util_pct is not None:
                sens.append(f"{gpu_snap.gpu_util_pct:.0f}%")
            self.lbl_sensors.set_text(" · ".join(sens))

        parts = []
        if gpu_snap is not None and gpu_snap.gtt_used is not None:
            parts.append(f"GTT: {gpu_snap.gtt_used / GIB:.2f} GB")
        if ram_snap is not None:
            parts.append(f"RAM: {ram_snap.used / GIB:.1f}/{ram_snap.total / GIB:.1f} GB")
        if parts:
            self.lbl_mem2.set_text("  |  ".join(parts))

        with self.lock:
            st = self.run_state
            step = self.current_step
            lm = dict(self.latest_metric)

        ctx = self.lbl_status.get_style_context()
        for c in ("status-idle", "status-run", "status-err"):
            ctx.remove_class(c)
        if st == "running":
            self.lbl_status.set_text("● TEST")
            ctx.add_class("status-run")
            self.lbl_step.set_text(step)
            if lm:
                self.val_prefill.set_text(lm.get("prefill", "-"))
                self.val_gen.set_text(lm.get("gen", "-"))
                self.val_peak.set_text(lm.get("peak", "-"))
        elif st == "error":
            self.lbl_status.set_text("● HATA")
            ctx.add_class("status-err")
            self.lbl_step.set_text("")
        else:
            self.lbl_status.set_text("● CANLI")
            ctx.add_class("status-idle")
            self.lbl_step.set_text("")

        return True

    def _on_destroy(self, *_args: Any) -> None:
        self._alive = False
        self._persist_now()
        self._on_stop_bench()
        Gtk.main_quit()


def main() -> int:
    p = argparse.ArgumentParser(description="vramfit masaüstü yapışkan performans HUD widget'ı (GTK3).")
    p.add_argument("--url", default="http://127.0.0.1:11434", help="Varsayılan yerel LLM sunucu adresi")
    p.add_argument("--gpu", default=None, help="Belirli GPU seçimi (varsayılan: en yüksek VRAM'li ayrık GPU)")
    p.add_argument(
        "--install-desktop",
        action="store_true",
        help="Ubuntu uygulama menüsüne 'vramfit HUD' kısayolu (~/.local/share/applications/vramfit.desktop) ekle.",
    )
    args = p.parse_args()

    if args.install_desktop:
        path = install_desktop_entry(args.url)
        print(f"[OK] Uygulama kısayolu oluşturuldu: {path}")
        return 0

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    VramfitHudWindow(endpoint_url=args.url, gpu_selector=args.gpu)
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
