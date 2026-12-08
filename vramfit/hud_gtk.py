"""Linux GTK3 Obsidian Telemetry floating sticky HUD (Google Stitch Design System)."""

from __future__ import annotations

import collections
import json
import logging
import os
import signal
from pathlib import Path
from typing import Any

from . import GIB
from .hud_common import (
    REPO_DIR,
    clamp_position,
    format_mini_table_pango,
    list_json_reports,
    load_hud_config,
    render_sparkline,
    save_hud_config,
    short_gpu_name,
)
from .hud_controller import HudController
from .reports import fmt_gb, fmt_tps, format_markdown_report

logger = logging.getLogger(__name__)

CSS = b"""
window.hud-win { background-color: transparent; }

/* Double-layer dark contrast contour: crisp on both pure white & dark backgrounds */
.hud-frame {
    margin: 8px;
    background-color: rgba(9, 13, 22, 0.88);
    border: 1.5px solid rgba(2, 4, 9, 0.96);
    border-radius: 14px;
    box-shadow:
        inset 0 0 0 1px rgba(255, 255, 255, 0.09),
        0 0 0 1px rgba(0, 0, 0, 0.85),
        0 8px 22px rgba(0, 0, 0, 0.52);
}
.hud-frame.pill-mode {
    border-radius: 999px;
}
.hud-frame.alpha-light { background-color: rgba(9, 13, 22, 0.72); }
.hud-frame.alpha-solid { background-color: rgba(9, 13, 22, 0.97); }

.hud-root { padding: 11px 14px 12px 14px; }
.pill-root { padding: 6px 12px 6px 12px; }

label {
    color: #f8fafc;
    font-family: "Inter", "Ubuntu", "Cantarell", "DejaVu Sans", sans-serif;
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.85);
}
.mono { font-family: "JetBrains Mono", "Ubuntu Mono", "DejaVu Sans Mono", monospace; }

.brand-wordmark {
    font-weight: 700;
    font-size: 11px;
    color: #e2e8f0;
    letter-spacing: 1.4px;
}
.dot-live { color: #10b981; font-size: 11px; }
.dot-run  { color: #f59e0b; font-size: 11px; }
.dot-err  { color: #ef4444; font-size: 11px; }

.hw-name { color: #cbd5e1; font-size: 11px; font-weight: 500; }
.sensor-cyan { color: #00e5ff; font-size: 11px; font-weight: 600; }
.muted { color: #64748b; font-size: 10.5px; }
.subtle { color: #94a3b8; font-size: 10.5px; }

/* Frameless ghost header buttons (Stitch style) */
.ghost-btn {
    background-color: transparent;
    background-image: none;
    border: none;
    border-radius: 6px;
    color: #94a3b8;
    padding: 2px 5px;
    min-height: 20px;
    min-width: 20px;
    font-size: 11px;
    box-shadow: none;
}
.ghost-btn:hover {
    background-color: rgba(255, 255, 255, 0.08);
    color: #f8fafc;
}
.ghost-btn.pinned { color: #00e5ff; }
.ghost-btn.eject:hover {
    background-color: rgba(245, 158, 11, 0.16);
    color: #fbbf24;
}
.ghost-btn.close-btn:hover {
    background-color: rgba(239, 68, 68, 0.18);
    color: #f87171;
}

/* VRAM gradient gauge bar */
progressbar trough {
    background-color: #05080f;
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 99px;
    min-height: 7px;
}
progressbar progress {
    border: none;
    border-radius: 99px;
    min-height: 7px;
}
progressbar.bar-ok progress {
    background-image: linear-gradient(90deg, #10b981, #00e5ff);
}
progressbar.bar-warn progress {
    background-image: linear-gradient(90deg, #10b981, #f59e0b);
}
progressbar.bar-bad progress {
    background-image: linear-gradient(90deg, #f59e0b, #ef4444);
}

/* Recessed sparkline well */
.spark-well {
    color: #00e5ff;
    background-color: #05080f;
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 7px;
    padding: 3px 7px;
    font-size: 11px;
    letter-spacing: 0.5px;
}

/* Hairline-separated Ollama model strip */
.hairline-strip {
    border-top: 1px solid rgba(255, 255, 255, 0.07);
    border-bottom: 1px solid rgba(255, 255, 255, 0.07);
    padding: 5px 0px;
    margin: 2px 0px;
}
.loaded-ok   { color: #10b981; font-size: 11px; font-weight: 600; }
.loaded-warn { color: #f59e0b; font-size: 11px; font-weight: 700; }
.loaded-none { color: #64748b; font-size: 10.5px; }

/* 3-column hairline-divided telemetry strip */
.metric-cell { padding: 2px 6px; }
.metric-cell.mid {
    border-left: 1px solid rgba(255, 255, 255, 0.07);
    border-right: 1px solid rgba(255, 255, 255, 0.07);
}
.metric-key {
    color: #64748b;
    font-size: 9.5px;
    font-weight: 600;
    letter-spacing: 0.8px;
}
.sweet-lbl {
    color: #fbbf24;
    font-weight: 600;
    font-size: 11px;
}

/* Drawer & recessed inputs (overrides Ubuntu Yaru orange focus/selection) */
.drawer {
    border-top: 1px solid rgba(255, 255, 255, 0.08);
    padding-top: 9px;
    margin-top: 4px;
}
entry {
    background-image: none;
    background-color: #05080f;
    color: #e2e8f0;
    caret-color: #00e5ff;
    border: 1px solid rgba(255, 255, 255, 0.10);
    border-radius: 7px;
    padding: 3px 8px;
    min-height: 26px;
    font-size: 11px;
    box-shadow: none;
}
entry:focus {
    border-color: #00e5ff;
    box-shadow: 0 0 0 1px rgba(0, 229, 255, 0.25);
}
entry selection {
    background-color: rgba(0, 229, 255, 0.28);
    color: #ffffff;
}
combobox button {
    background-image: none;
    background-color: #05080f;
    color: #e2e8f0;
    border: 1px solid rgba(255, 255, 255, 0.10);
    border-radius: 7px;
    padding: 2px 8px;
    min-height: 26px;
    font-size: 11px;
    box-shadow: none;
}
combobox button:hover { border-color: rgba(0, 229, 255, 0.45); }

.cta-btn {
    background-image: none;
    background-color: #00e5ff;
    color: #061018;
    border: none;
    border-radius: 7px;
    font-weight: 700;
    font-size: 11.5px;
    padding: 4px 12px;
    min-height: 26px;
    box-shadow: none;
}
.cta-btn:hover { background-color: #5eeeff; }

.stop-btn {
    background-image: none;
    background-color: rgba(239, 68, 68, 0.22);
    color: #fca5a5;
    border: 1px solid rgba(239, 68, 68, 0.55);
    border-radius: 7px;
    font-weight: 700;
    font-size: 11.5px;
    padding: 4px 11px;
    min-height: 26px;
}
.md-btn {
    background-image: none;
    background-color: #05080f;
    color: #cbd5e1;
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 7px;
    font-weight: 600;
    font-size: 10.5px;
    padding: 2px 8px;
    min-height: 26px;
}
.md-btn:hover { border-color: #00e5ff; color: #00e5ff; }

.results-well {
    background-color: #05080f;
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 8px;
    padding: 7px 9px;
    font-size: 10.5px;
}
"""


def run_gtk_hud(
    endpoint_url: str,
    gpu_selector: str | None,
    screenshot_path: str | None = None,
    record_gif_path: str | None = None,
    force_expanded: bool = False,
    force_pill: bool = False,
) -> int:
    if os.environ.get("DISPLAY") and "GDK_BACKEND" not in os.environ:
        os.environ["GDK_BACKEND"] = "x11"

    import gi  # type: ignore[import-untyped]

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk  # type: ignore[import-untyped]

    class VramfitGtkWindow(Gtk.Window):
        def __init__(self) -> None:
            super().__init__(title="vramfit HUD")
            saved = load_hud_config()
            initial_url = endpoint_url or str(saved.get("endpoint_url") or "http://127.0.0.1:11434")
            self.ctrl = HudController(endpoint_url=initial_url, gpu_selector=gpu_selector)

            self.pinned: bool = bool(saved.get("pinned", True))
            self.pill_mode: bool = True if force_pill else (False if (force_expanded or record_gif_path) else bool(saved.get("pill_mode", False)))
            self.expanded: bool = True if (force_expanded or record_gif_path) else bool(saved.get("expanded", False))
            self.alpha_mode: int = int(saved.get("alpha_mode", 0)) % 3
            self.saved_pos = (int(saved["x"]), int(saved["y"])) if ("x" in saved and "y" in saved) else None
            self._save_timer_id: int | None = None
            self._capture_mode = bool(screenshot_path or record_gif_path)
            self._gif_frames: list[Any] = []
            self._gif_tick = 0

            self.spark_pts: collections.deque[float] = collections.deque([0.0] * 36, maxlen=36)
            self.active_report: dict[str, Any] | None = None
            self.report_paths: list[Path] = []
            self._last_gen_short: str = "-"

            self.set_decorated(False)
            self.set_resizable(False)
            self.set_keep_above(self.pinned)
            self.set_app_paintable(True)
            logo_file = REPO_DIR / "assets" / "logo.png"
            if logo_file.is_file():
                try:
                    self.set_icon_from_file(str(logo_file))
                except GLib.Error as exc:
                    logger.debug("Could not set window icon: %s", exc)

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
            self._trigger_model_refresh()

            self.show_all()
            self.btn_stop.set_visible(False)
            self._sync_mode_visibility()
            if self.saved_pos is not None and not self._capture_mode:
                GLib.idle_add(self._restore_position)
            else:
                GLib.idle_add(self._snap_corner, "right")

            self._tick()
            GLib.timeout_add(500, self._tick)

            if screenshot_path:
                GLib.timeout_add(1100, self._take_screenshot_and_quit, screenshot_path)
            elif record_gif_path:
                GLib.timeout_add(320, self._capture_gif_frame, record_gif_path)

        def _grab_pil_frame(self) -> Any | None:
            from PIL import Image  # type: ignore[import-untyped]

            gdk_win = self.get_window()
            if gdk_win is None:
                return None
            w, h = self.get_size()
            pb = Gdk.pixbuf_get_from_window(gdk_win, 0, 0, w, h)
            if pb is None:
                return None
            mode = "RGBA" if pb.get_has_alpha() else "RGB"
            img = Image.frombytes(mode, (pb.get_width(), pb.get_height()), pb.get_pixels(), "raw", mode, pb.get_rowstride())
            bg = Image.new("RGB", img.size, (241, 245, 249))  # light studio neutral to show off obsidian contour!
            if mode == "RGBA":
                bg.paste(img, (0, 0), img.split()[3])
            else:
                bg.paste(img, (0, 0))
            return bg

        def _take_screenshot_and_quit(self, path: str) -> bool:
            gdk_win = self.get_window()
            if gdk_win is not None:
                w, h = self.get_size()
                pb = Gdk.pixbuf_get_from_window(gdk_win, 0, 0, w, h)
                if pb is not None:
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                    pb.savev(path, "png", [], [])
            self.destroy()
            return False

        def _capture_gif_frame(self, path: str) -> bool:
            self._gif_tick += 1
            frame = self._grab_pil_frame()
            if frame is not None:
                self._gif_frames.append(frame)
            if self._gif_tick >= 16:
                if self._gif_frames:
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                    self._gif_frames[0].save(
                        path,
                        save_all=True,
                        append_images=self._gif_frames[1:],
                        duration=320,
                        loop=0,
                        optimize=True,
                    )
                self.destroy()
                return False
            return True

        def _build_ui(self) -> None:
            self.frame_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            self.frame_box.get_style_context().add_class("hud-frame")
            self.add(self.frame_box)

            # === 01: MICRO-PILL COLLAPSED BAR ===
            self.pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.pill_box.get_style_context().add_class("pill-root")
            self.lbl_pill_dot = Gtk.Label(label="●")
            self.lbl_pill_dot.get_style_context().add_class("dot-live")
            self.lbl_pill_text = Gtk.Label(xalign=0)
            self.lbl_pill_text.get_style_context().add_class("mono")
            btn_unpill = self._ghost_btn("⤢", "Expand full HUD", self._toggle_pill)
            self.pill_box.pack_start(self.lbl_pill_dot, False, False, 0)
            self.pill_box.pack_start(self.lbl_pill_text, True, True, 0)
            self.pill_box.pack_end(btn_unpill, False, False, 0)
            self.frame_box.pack_start(self.pill_box, False, False, 0)

            # === 02: FULL OBSIDIAN TELEMETRY CARD ===
            self.full_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            self.full_box.get_style_context().add_class("hud-root")
            self.full_box.set_size_request(322, -1)
            self.frame_box.pack_start(self.full_box, True, True, 0)

            # Ghost header bar
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
            self.lbl_dot = Gtk.Label(label="●")
            self.lbl_dot.get_style_context().add_class("dot-live")
            lbl_brand = Gtk.Label(label="VRAMFIT")
            lbl_brand.get_style_context().add_class("brand-wordmark")
            top.pack_start(self.lbl_dot, False, False, 0)
            top.pack_start(lbl_brand, False, False, 4)
            top.pack_start(Gtk.Box(), True, True, 0)

            self.btn_alpha = self._ghost_btn("◐", "Opacity (88% / 72% / 97%)", self._cycle_alpha)
            self.btn_left = self._ghost_btn("↤", "Snap top-left", lambda *_: self._snap_corner("left"))
            self.btn_right = self._ghost_btn("↦", "Snap top-right", lambda *_: self._snap_corner("right"))
            self.btn_pin = self._ghost_btn("📌", "Always on top", self._toggle_pin)
            if self.pinned:
                self.btn_pin.get_style_context().add_class("pinned")
            self.btn_pill = self._ghost_btn("▭", "Collapse to Micro-Pill", self._toggle_pill)
            self.btn_expand = self._ghost_btn("▾", "Toggle benchmark & results drawer", self._toggle_drawer)
            btn_close = self._ghost_btn("✕", "Close", lambda *_: self.destroy())
            btn_close.get_style_context().add_class("close-btn")
            for b in (self.btn_alpha, self.btn_left, self.btn_right, self.btn_pin, self.btn_pill, self.btn_expand, btn_close):
                top.pack_start(b, False, False, 0)
            self.full_box.pack_start(top, False, False, 0)

            # Hardware + cyan sensors row
            gpu_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.lbl_gpu = Gtk.Label(label=self._gpu_header_text(), xalign=0)
            self.lbl_gpu.get_style_context().add_class("hw-name")
            self.lbl_sensors = Gtk.Label(label="", xalign=1)
            self.lbl_sensors.get_style_context().add_class("sensor-cyan")
            self.lbl_sensors.get_style_context().add_class("mono")
            gpu_row.pack_start(self.lbl_gpu, True, True, 0)
            gpu_row.pack_end(self.lbl_sensors, False, False, 0)
            self.full_box.pack_start(gpu_row, False, False, 0)

            # Hero VRAM readout (large bold used / muted total + vivid %)
            vram_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            self.lbl_vram_hero = Gtk.Label(xalign=0)
            self.lbl_vram_hero.get_style_context().add_class("mono")
            self.lbl_vram_pct = Gtk.Label(xalign=1)
            self.lbl_vram_pct.get_style_context().add_class("mono")
            vram_row.pack_start(self.lbl_vram_hero, True, True, 0)
            vram_row.pack_end(self.lbl_vram_pct, False, False, 0)
            self.full_box.pack_start(vram_row, False, False, 0)

            self.vram_bar = Gtk.ProgressBar()
            self.vram_bar.set_show_text(False)
            self.vram_bar.get_style_context().add_class("bar-ok")
            self.full_box.pack_start(self.vram_bar, False, False, 0)

            self.lbl_spark = Gtk.Label(label="▁" * 36, xalign=0)
            self.lbl_spark.get_style_context().add_class("mono")
            self.lbl_spark.get_style_context().add_class("spark-well")
            self.full_box.pack_start(self.lbl_spark, False, False, 0)

            # Split GTT (left) & RAM (right)
            mem_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.lbl_gtt = Gtk.Label(label="", xalign=0)
            self.lbl_gtt.get_style_context().add_class("subtle")
            self.lbl_gtt.get_style_context().add_class("mono")
            self.lbl_ram = Gtk.Label(label="", xalign=1)
            self.lbl_ram.get_style_context().add_class("subtle")
            self.lbl_ram.get_style_context().add_class("mono")
            mem_row.pack_start(self.lbl_gtt, True, True, 0)
            mem_row.pack_end(self.lbl_ram, False, False, 0)
            self.full_box.pack_start(mem_row, False, False, 0)

            # Hairline-separated Active Ollama Model strip
            loaded_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            loaded_row.get_style_context().add_class("hairline-strip")
            self.lbl_loaded = Gtk.Label(label="VRAM idle (no loaded Ollama model)", xalign=0)
            self.lbl_loaded.get_style_context().add_class("loaded-none")
            self.lbl_loaded.get_style_context().add_class("mono")
            self.lbl_loaded.set_ellipsize(3)
            self.btn_eject = self._ghost_btn("⏏", "Unload active Ollama models from VRAM", self._on_eject)
            self.btn_eject.get_style_context().add_class("eject")
            self.btn_eject.set_sensitive(False)
            loaded_row.pack_start(self.lbl_loaded, True, True, 0)
            loaded_row.pack_end(self.btn_eject, False, False, 0)
            self.full_box.pack_start(loaded_row, False, False, 0)

            # 3-column hairline-divided telemetry strip (Stitch style — no heavy boxes!)
            grid = Gtk.Grid(column_homogeneous=True, column_spacing=0)
            self.val_prefill = self._make_metric_cell(grid, 0, "PREFILL", False)
            self.val_gen = self._make_metric_cell(grid, 1, "GEN", True)
            self.val_peak = self._make_metric_cell(grid, 2, "PEAK", False)
            self.full_box.pack_start(grid, False, False, 1)

            # Sweet Spot + live step
            foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            self.lbl_sweet = Gtk.Label(label="★ No report yet", xalign=0)
            self.lbl_sweet.get_style_context().add_class("sweet-lbl")
            self.lbl_step = Gtk.Label(label="", xalign=1)
            self.lbl_step.get_style_context().add_class("muted")
            self.lbl_step.get_style_context().add_class("mono")
            foot.pack_start(self.lbl_sweet, True, True, 0)
            foot.pack_end(self.lbl_step, False, False, 0)
            self.full_box.pack_start(foot, False, False, 0)

            # === EXPANDABLE BENCHMARK DRAWER ===
            self.drawer_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            self.drawer_box.get_style_context().add_class("drawer")

            url_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            self.ent_url = Gtk.Entry()
            self.ent_url.set_text(self.ctrl.endpoint_url)
            self.ent_url.set_can_focus(True)
            self.ent_url.set_tooltip_text("LLM server URL (Ollama :11434, llama-server :8080, LM Studio :1234)")
            self.ent_url.connect("activate", self._on_apply_url)
            btn_url = self._ghost_btn("↻", "Apply URL and refresh models", self._on_apply_url)
            url_row.pack_start(self.ent_url, True, True, 0)
            url_row.pack_end(btn_url, False, False, 0)
            self.drawer_box.pack_start(url_row, False, False, 0)

            if len(self.ctrl.gpus) > 1:
                self.cmb_gpu = Gtk.ComboBoxText()
                active_g = 0
                for i, g in enumerate(self.ctrl.gpus):
                    self.cmb_gpu.append(g.id, f"{g.id} · {short_gpu_name(g.name)} ({g.vram_total / GIB:.0f}G)")
                    if self.ctrl.gpu and g.id == self.ctrl.gpu.id:
                        active_g = i
                self.cmb_gpu.set_active(active_g)
                self.cmb_gpu.connect("changed", self._on_gpu_changed)
                self.drawer_box.pack_start(self.cmb_gpu, False, False, 0)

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
            self.btn_start = Gtk.Button(label="▶ Run")
            self.btn_start.set_can_focus(False)
            self.btn_start.get_style_context().add_class("cta-btn")
            self.btn_start.connect("clicked", self._on_start_bench)
            self.btn_stop = Gtk.Button(label="■ Stop")
            self.btn_stop.set_can_focus(False)
            self.btn_stop.get_style_context().add_class("stop-btn")
            self.btn_stop.connect("clicked", lambda *_: self.ctrl.stop_bench())
            self.cmb_report = Gtk.ComboBoxText()
            self.cmb_report.set_hexpand(True)
            self.cmb_report.connect("changed", self._on_report_selected)
            self.btn_md = Gtk.Button(label="MD")
            self.btn_md.set_tooltip_text("Copy active report as Reddit/GitHub Markdown")
            self.btn_md.set_can_focus(False)
            self.btn_md.get_style_context().add_class("md-btn")
            self.btn_md.connect("clicked", self._on_copy_md)
            row2.pack_start(self.btn_start, False, False, 0)
            row2.pack_start(self.btn_stop, False, False, 0)
            row2.pack_start(self.cmb_report, True, True, 0)
            row2.pack_start(self.btn_md, False, False, 0)
            self.drawer_box.pack_start(row2, False, False, 0)

            self.lbl_table = Gtk.Label(xalign=0, yalign=0)
            self.lbl_table.get_style_context().add_class("mono")
            self.lbl_table.get_style_context().add_class("results-well")
            self.lbl_table.set_selectable(True)
            self.lbl_table.set_markup("<span foreground='#64748b'>No measurements yet.</span>")
            self.drawer_box.pack_start(self.lbl_table, False, False, 0)
            self.full_box.pack_start(self.drawer_box, False, False, 0)

            # Keep focus off URL entry on initial open so text isn't highlighted
            self.set_focus(None)

        def _gpu_header_text(self) -> str:
            g = self.ctrl.gpu
            return f"{short_gpu_name(g.name)} · {g.vram_total / GIB:.0f}G" if g else "No GPU sensor"

        def _ghost_btn(self, text: str, tooltip: str, cb: Any) -> Gtk.Button:
            b = Gtk.Button(label=text)
            b.set_tooltip_text(tooltip)
            b.set_can_focus(False)
            b.get_style_context().add_class("ghost-btn")
            b.connect("clicked", cb)
            return b

        def _make_metric_cell(self, grid: Gtk.Grid, col: int, title: str, is_mid: bool) -> Gtk.Label:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            box.get_style_context().add_class("metric-cell")
            if is_mid:
                box.get_style_context().add_class("mid")
            k = Gtk.Label(label=title, xalign=0)
            k.get_style_context().add_class("metric-key")
            v = Gtk.Label(xalign=0)
            v.get_style_context().add_class("mono")
            v.set_markup("<span foreground='#64748b'>-</span>")
            box.pack_start(k, False, False, 0)
            box.pack_start(v, False, False, 0)
            grid.attach(box, col, 0, 1, 1)
            return v

        def _set_metric_markup(self, lbl: Gtk.Label, raw_str: str, accent: str = "#f8fafc") -> None:
            if not raw_str or raw_str == "-":
                lbl.set_markup("<span foreground='#64748b'>-</span>")
                return
            parts = raw_str.split(" ", 1)
            num = parts[0]
            unit = parts[1] if len(parts) > 1 else ""
            lbl.set_markup(
                f"<span foreground='{accent}' font='11.5'><b>{num}</b></span>"
                + (f" <span foreground='#64748b' font='9'>{unit}</span>" if unit else "")
            )

        def _sync_mode_visibility(self) -> None:
            fctx = self.frame_box.get_style_context()
            if self.pill_mode:
                fctx.add_class("pill-mode")
                self.pill_box.set_visible(True)
                self.full_box.set_visible(False)
                self.resize(250, 10)
            else:
                fctx.remove_class("pill-mode")
                self.pill_box.set_visible(False)
                self.full_box.set_visible(True)
                self.drawer_box.set_visible(self.expanded)
                self.btn_expand.set_label("▴" if self.expanded else "▾")
                self.resize(330, 10)
            self.set_focus(None)

        def _toggle_pill(self, *_args: Any) -> None:
            self.pill_mode = not self.pill_mode
            self._sync_mode_visibility()
            self._schedule_persist()

        def _persist_now(self) -> bool:
            self._save_timer_id = None
            if self._capture_mode:
                return False
            x, y = self.get_position()
            save_hud_config(
                {
                    "x": x,
                    "y": y,
                    "pinned": self.pinned,
                    "alpha_mode": self.alpha_mode,
                    "expanded": self.expanded,
                    "pill_mode": self.pill_mode,
                    "endpoint_url": self.ctrl.endpoint_url,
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
            if self.saved_pos is None:
                return False
            x, y = self.saved_pos
            display = Gdk.Display.get_default()
            if display is not None:
                monitor = display.get_primary_monitor() or display.get_monitor(0)
                if monitor is not None:
                    geo = monitor.get_workarea()
                    win_w, win_h = self.get_size()
                    x, y = clamp_position(x, y, max(win_w, 260), max(win_h, 48), geo.x, geo.y, geo.width, geo.height)
            self.move(x, y)
            return False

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
            x = geo.x + margin if side == "left" else geo.x + geo.width - max(win_w, 336) - margin
            self.move(x, geo.y + margin)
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
            (ctx.add_class if self.pinned else ctx.remove_class)("pinned")
            self._schedule_persist()

        def _toggle_drawer(self, *_args: Any) -> None:
            self.expanded = not self.expanded
            self._sync_mode_visibility()
            self._schedule_persist()

        def _on_apply_url(self, *_args: Any) -> None:
            clean = self.ctrl.set_endpoint_url(self.ent_url.get_text())
            self.ent_url.set_text(clean)
            self.set_focus(None)
            self._schedule_persist()
            self._trigger_model_refresh()

        def _on_gpu_changed(self, combo: Gtk.ComboBoxText) -> None:
            gid = combo.get_active_id()
            if gid:
                self.ctrl.set_gpu_by_id(gid)
                self.lbl_gpu.set_text(self._gpu_header_text())

        def _trigger_model_refresh(self) -> None:
            self.ctrl.refresh_models_async(lambda models: GLib.idle_add(self._populate_models, models))

        def _populate_models(self, models: list[str]) -> bool:
            self.cmb_model.remove_all()
            items = models or ["qwen3:14b"]
            active_idx = 0
            for i, m in enumerate(items):
                self.cmb_model.append_text(m)
                if "qwen3:14b" in m:
                    active_idx = i
            self.cmb_model.set_active(active_idx)
            return False

        def _on_eject(self, *_args: Any) -> None:
            if self.ctrl.unload_models_async(lambda models: GLib.idle_add(self._render_loaded, models)):
                self.btn_eject.set_sensitive(False)
                self.lbl_loaded.set_text("Unloading VRAM...")

        def _render_loaded(self, models: list[dict[str, Any]]) -> bool:
            ctx = self.lbl_loaded.get_style_context()
            for c in ("loaded-ok", "loaded-warn", "loaded-none"):
                ctx.remove_class(c)
            if not models:
                self.lbl_loaded.set_text("VRAM idle (no loaded Ollama model)")
                ctx.add_class("loaded-none")
                self.btn_eject.set_sensitive(False)
                return False
            m = models[0]
            extra = f" +{len(models) - 1}" if len(models) > 1 else ""
            gb = m["size_vram_bytes"] / GIB
            gpu_pct = m["gpu_pct"]
            if gpu_pct < 98.0:
                self.lbl_loaded.set_text(f"⚠ {m['name']}{extra} · {gpu_pct:.0f}% GPU · {gb:.1f}G")
                ctx.add_class("loaded-warn")
            else:
                self.lbl_loaded.set_text(f"● {m['name']}{extra} · 100% GPU · {gb:.1f}G")
                ctx.add_class("loaded-ok")
            self.btn_eject.set_sensitive(True)
            return False

        def _on_copy_md(self, *_args: Any) -> None:
            if not self.active_report:
                return
            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_text(format_markdown_report(self.active_report), -1)
            cb.store()
            self.btn_md.set_label("✓ MD")
            GLib.timeout_add(1500, lambda: (self.btn_md.set_label("MD"), False)[1])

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
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                logger.debug("Failed loading report %s: %s", path, exc)
                return
            self.active_report = data
            sw = data.get("sweet_spot")
            results = data.get("results") or []
            ok_rows = [r for r in results if r.get("status") == "OK"]
            ref = sw or (ok_rows[-1] if ok_rows else None)
            if ref:
                self._set_metric_markup(self.val_prefill, fmt_tps(ref.get("prefill_tps")), "#f8fafc")
                self._set_metric_markup(self.val_gen, fmt_tps(ref.get("gen_tps")), "#00e5ff")
                self._set_metric_markup(self.val_peak, fmt_gb(ref.get("peak_vram_bytes")), "#f8fafc")
                self._last_gen_short = fmt_tps(ref.get("gen_tps"))
            self.lbl_sweet.set_text(
                f"★ Sweet Spot · ctx={sw['context']} · {fmt_tps(sw.get('gen_tps'))}" if sw else "★ No Sweet Spot"
            )
            self.lbl_table.set_markup(format_mini_table_pango(results, sw))

        def _on_start_bench(self, *_args: Any) -> None:
            model = self.cmb_model.get_active_text() or "qwen3:14b"
            preset = self.cmb_preset.get_active_text() or "4K–32K"
            started = self.ctrl.start_bench(
                model=model,
                preset=preset,
                on_table=lambda txt: GLib.idle_add(self.lbl_table.set_text, txt),
                on_finish=lambda rc, out_p: GLib.idle_add(self._on_bench_finished, rc, out_p),
            )
            if started:
                self.btn_start.set_visible(False)
                self.btn_stop.set_visible(True)
                self.lbl_table.set_markup(f"<span foreground='#00e5ff'>Running {model} ({preset})...</span>")

        def _on_bench_finished(self, _rc: int, out_path: Path) -> bool:
            self.btn_start.set_visible(True)
            self.btn_stop.set_visible(False)
            if out_path.is_file():
                self._load_reports_and_latest(select_name=out_path.name)
            return False

        def _tick(self) -> bool:
            st = self.ctrl.snapshot()
            gpu_snap, ram_snap = st.gpu_snap, st.ram_snap

            if gpu_snap is not None and gpu_snap.vram_total > 0:
                used_g = gpu_snap.vram_used / GIB
                tot_g = gpu_snap.vram_total / GIB
                pct = (gpu_snap.vram_used / gpu_snap.vram_total) * 100.0
                pct_col = "#ef4444" if pct >= 90.0 else ("#f59e0b" if pct >= 75.0 else "#10b981")

                self.lbl_vram_hero.set_markup(
                    f"<span foreground='#ffffff' font='14'><b>{used_g:.2f}</b></span>"
                    f" <span foreground='#64748b' font='10'>/ {tot_g:.2f} GB</span>"
                )
                self.lbl_vram_pct.set_markup(f"<span foreground='{pct_col}' font='11'><b>{pct:.1f}%</b></span>")

                self.vram_bar.set_fraction(max(0.0, min(1.0, pct / 100.0)))
                bctx = self.vram_bar.get_style_context()
                for cls in ("bar-ok", "bar-warn", "bar-bad"):
                    bctx.remove_class(cls)
                bctx.add_class("bar-bad" if pct >= 90.0 else ("bar-warn" if pct >= 75.0 else "bar-ok"))

                self.spark_pts.append(pct)
                self.lbl_spark.set_text(render_sparkline(list(self.spark_pts)))

                sens = []
                if gpu_snap.temp_c is not None:
                    sens.append(f"{gpu_snap.temp_c:.0f}°C")
                if gpu_snap.power_w is not None:
                    sens.append(f"{gpu_snap.power_w:.0f}W")
                if gpu_snap.gpu_util_pct is not None:
                    sens.append(f"{gpu_snap.gpu_util_pct:.0f}%")
                self.lbl_sensors.set_text(" · ".join(sens))

                # Micro-pill single-line summary
                t_part = f"<span foreground='#00e5ff'>{gpu_snap.temp_c:.0f}°C</span>" if gpu_snap.temp_c is not None else ""
                sep = "  <span foreground='#334155'>│</span>  "
                pill_bits = [f"<span foreground='#f8fafc'><b>{used_g:.1f}/{tot_g:.0f}G</b></span>"]
                if t_part:
                    pill_bits.append(t_part)
                if self._last_gen_short and self._last_gen_short != "-":
                    pill_bits.append(f"<span foreground='#cbd5e1'>{self._last_gen_short}</span>")
                self.lbl_pill_text.set_markup(sep.join(pill_bits))

            self.lbl_gtt.set_text(
                f"GTT {gpu_snap.gtt_used / GIB:.2f} GB" if (gpu_snap and gpu_snap.gtt_used is not None) else ""
            )
            self.lbl_ram.set_text(
                f"RAM {ram_snap.used / GIB:.1f}/{ram_snap.total / GIB:.1f} GB" if ram_snap else ""
            )

            self._render_loaded(st.loaded_models)

            for dot in (self.lbl_dot, self.lbl_pill_dot):
                dctx = dot.get_style_context()
                for c in ("dot-live", "dot-run", "dot-err"):
                    dctx.remove_class(c)
                dctx.add_class("dot-run" if st.run_state == "running" else ("dot-err" if st.run_state == "error" else "dot-live"))

            if st.run_state == "running":
                self.lbl_step.set_text(st.current_step)
                if st.latest_metric:
                    self._set_metric_markup(self.val_prefill, st.latest_metric.get("prefill", "-"), "#f8fafc")
                    self._set_metric_markup(self.val_gen, st.latest_metric.get("gen", "-"), "#00e5ff")
                    self._set_metric_markup(self.val_peak, st.latest_metric.get("peak", "-"), "#f8fafc")
                    self._last_gen_short = st.latest_metric.get("gen", self._last_gen_short)
            else:
                self.lbl_step.set_text("")
            return True

        def _on_destroy(self, *_args: Any) -> None:
            self._persist_now()
            self.ctrl.shutdown()
            Gtk.main_quit()

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    VramfitGtkWindow()
    Gtk.main()
    return 0
