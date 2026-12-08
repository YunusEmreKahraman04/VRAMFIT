"""Linux GTK3 Minimalist Pro GUI floating HUD (1:1 Google Stitch Dark & Light Themes)."""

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
    AlertStatus,
    build_recommended_command,
    clamp_position,
    format_mini_table_pango,
    format_vram_processes_pango,
    list_json_reports,
    load_hud_config,
    resolve_asset_path,
    save_hud_config,
    short_gpu_name,
)
from .hud_controller import HudController
from .hud_graphics import render_sparkline_rgba, render_vram_bar_rgba
from .reports import fmt_gb, fmt_tps, format_markdown_report

logger = logging.getLogger(__name__)

AUTO_UNLOAD_STEPS = (0, 60, 120, 300)  # Off, 1m, 2m, 5m

THEME_TOKENS: dict[str, dict[str, str]] = {
    "dark": {
        "panel": "#14171c",
        "canvas": "#0e1014",
        "control": "#1b1f26",
        "input": "#14161a",
        "border": "rgba(255, 255, 255, 0.08)",
        "border_strong": "rgba(255, 255, 255, 0.14)",
        "border_subtle": "rgba(255, 255, 255, 0.06)",
        "hover_bg": "rgba(255, 255, 255, 0.06)",
        "text_pri": "#f3f4f6",
        "text_sec": "#8b949e",
        "text_mut": "#6e7681",
        "accent": "#58a6ff",
        "accent_soft": "rgba(88, 166, 255, 0.12)",
        "accent_bdr": "rgba(88, 166, 255, 0.35)",
        "cta_bg": "#f3f4f6",
        "cta_hover": "#ffffff",
        "cta_fg": "#0e1014",
        "ok": "#3fb950",
        "warn": "#d29922",
        "warn_bg": "rgba(210, 153, 34, 0.16)",
        "danger": "#f85149",
        "danger_bg": "rgba(248, 81, 73, 0.18)",
        "sel_bg": "rgba(88, 166, 255, 0.25)",
        "rgb_bg": "20,23,28",
    },
    "light": {
        "panel": "#ffffff",
        "canvas": "#f8fafc",
        "control": "#f1f5f9",
        "input": "#ffffff",
        "border": "#e2e8f0",
        "border_strong": "#cbd5e1",
        "border_subtle": "#e2e8f0",
        "hover_bg": "rgba(15, 23, 42, 0.05)",
        "text_pri": "#0f172a",
        "text_sec": "#475569",
        "text_mut": "#64748b",
        "accent": "#2563eb",
        "accent_soft": "rgba(37, 99, 235, 0.08)",
        "accent_bdr": "rgba(37, 99, 235, 0.35)",
        "cta_bg": "#0f172a",
        "cta_hover": "#1e293b",
        "cta_fg": "#ffffff",
        "ok": "#16a34a",
        "warn": "#d97706",
        "warn_bg": "rgba(217, 119, 6, 0.12)",
        "danger": "#dc2626",
        "danger_bg": "rgba(220, 38, 38, 0.12)",
        "sel_bg": "rgba(37, 99, 235, 0.16)",
        "rgb_bg": "255,255,255",
    },
}


def _build_css(theme: str) -> bytes:
    t = THEME_TOKENS["light" if theme == "light" else "dark"]
    css = f"""
window.hud-win {{ background-color: rgba(0, 0, 0, 0); }}

/* 1:1 Stitch Minimalist Pro GUI Panel -- zero outer margin or shadow halo */
.hud-frame {{
    margin: 0px;
    background-color: {t["panel"]};
    border: 1px solid {t["border_strong"]};
    border-radius: 8px;
    box-shadow: none;
}}
.hud-frame.pill-mode {{
    border-radius: 999px;
}}

/* Live Spillover / Thermal visual pulse (crisp border + inset glow, zero outer halo) */
.hud-frame.alert-warn {{
    border: 2px solid {t["warn"]};
    box-shadow: inset 0 0 0 1px {t["warn_bg"]};
}}
.hud-frame.alert-warn.pulse {{
    border: 2px solid {t["warn"]};
    box-shadow: inset 0 0 10px {t["warn_bg"]};
}}
.hud-frame.alert-crit {{
    border: 2px solid {t["danger"]};
    box-shadow: inset 0 0 0 1px {t["danger_bg"]};
}}
.hud-frame.alert-crit.pulse {{
    border: 2px solid {t["danger"]};
    box-shadow: inset 0 0 12px {t["danger_bg"]};
}}

.pill-root {{ padding: 6px 12px; }}

label {{
    color: {t["text_pri"]};
    font-family: "Inter", "Ubuntu", "Cantarell", "DejaVu Sans", sans-serif;
}}
.mono {{ font-family: "JetBrains Mono", "Ubuntu Mono", "DejaVu Sans Mono", monospace; }}

/* Section bands matching Stitch Minimalist Pro 1:1 */
.sec-header {{
    padding: 9px 15px 8px 15px;
    border-bottom: 1px solid {t["border"]};
}}
.sec-hw {{
    padding: 7px 15px;
    border-bottom: 1px solid {t["border_subtle"]};
}}
.sec-vram {{
    padding: 10px 15px 10px 15px;
    border-bottom: 1px solid {t["border"]};
}}
.sec-ollama {{
    background-color: {t["canvas"] if theme == "light" else "#181c22"};
    padding: 7px 15px;
    border-bottom: 1px solid {t["border"]};
}}
.sec-telemetry {{
    padding: 10px 15px;
    border-bottom: 1px solid {t["border"]};
}}
.sec-drawer {{
    background-color: {t["canvas"]};
    padding: 10px 15px 12px 15px;
    border-bottom-left-radius: 7px;
    border-bottom-right-radius: 7px;
}}

.brand-wordmark {{
    font-weight: 600;
    font-size: 11px;
    color: {t["text_pri"]};
    letter-spacing: 1.5px;
}}
.dot-live {{ color: {t["ok"]}; font-size: 9.5px; }}
.dot-run  {{ color: {t["warn"]}; font-size: 9.5px; }}
.dot-err  {{ color: {t["danger"]}; font-size: 9.5px; }}

.alert-chip-warn {{
    background-color: {t["warn_bg"]};
    color: {t["warn"]};
    border: 1px solid {t["warn"]};
    border-radius: 99px;
    padding: 1px 6px;
    font-size: 9px;
    font-weight: 700;
}}
.alert-chip-crit {{
    background-color: {t["danger_bg"]};
    color: {t["danger"]};
    border: 1px solid {t["danger"]};
    border-radius: 99px;
    padding: 1px 6px;
    font-size: 9px;
    font-weight: 700;
}}

.hw-name {{ color: {t["text_pri"]}; font-size: 11px; font-weight: 500; }}
.sensor-sec {{ color: {t["text_sec"]}; font-size: 10.5px; font-weight: 500; }}
.muted {{ color: {t["text_mut"]}; font-size: 10px; }}
.subtle {{ color: {t["text_sec"]}; font-size: 10px; }}

/* Frameless ghost micro-icon buttons */
.ghost-btn {{
    background-color: transparent;
    background-image: none;
    border: none;
    border-radius: 5px;
    color: {t["text_mut"]};
    padding: 1px 5px;
    min-height: 20px;
    min-width: 20px;
    font-size: 11px;
    box-shadow: none;
}}
.ghost-btn label {{ color: {t["text_mut"]}; }}
.ghost-btn:hover {{
    background-color: {t["hover_bg"]};
    color: {t["text_pri"]};
}}
.ghost-btn:hover label {{ color: {t["text_pri"]}; }}
.ghost-btn.pinned, .ghost-btn.pinned label {{ color: {t["accent"]}; }}
.ghost-btn.eject, .ghost-btn.eject label {{ color: {t["text_sec"]}; }}
.ghost-btn.eject:hover {{
    background-color: {t["hover_bg"]};
}}
.ghost-btn.eject:hover label {{ color: {t["text_pri"]}; }}
.ghost-btn.close-btn:hover {{
    background-color: {t["danger_bg"]};
}}
.ghost-btn.close-btn:hover label {{ color: {t["danger"]}; }}

/* 3-column hairline-divided telemetry strip */
.metric-cell {{ padding: 1px 6px; }}
.metric-cell.left {{ padding-left: 0px; }}
.metric-cell.mid {{
    padding: 1px 10px;
    border-left: 1px solid {t["border"]};
    border-right: 1px solid {t["border"]};
}}
.metric-cell.right {{ padding-left: 10px; padding-right: 0px; }}
.metric-key {{
    color: {t["text_sec"]};
    font-size: 9px;
    font-weight: 600;
    letter-spacing: 0.8px;
}}

/* Stitch Minimalist Pro boxed Sweet Spot pill */
.sweet-pill {{
    margin-top: 9px;
    padding: 5px 9px;
    background-color: {t["control"]};
    border: 1px solid {t["border_subtle"]};
    border-radius: 5px;
}}
.sweet-lbl {{
    color: {t["text_sec"]};
    font-weight: 500;
    font-size: 10px;
}}

/* Drawer inputs */
entry {{
    background-image: none;
    background-color: {t["input"]};
    color: {t["text_pri"]};
    caret-color: {t["accent"]};
    border: 1px solid {t["border"]};
    border-radius: 5px;
    padding: 2px 8px;
    min-height: 26px;
    font-size: 10.5px;
    box-shadow: none;
}}
entry:focus {{
    border-color: {t["accent"]};
    box-shadow: none;
}}
entry selection {{
    background-color: {t["sel_bg"]};
    color: {t["text_pri"]};
}}
combobox button {{
    background-image: none;
    background-color: {t["input"]};
    color: {t["text_pri"]};
    border: 1px solid {t["border"]};
    border-radius: 5px;
    padding: 2px 7px;
    min-height: 26px;
    font-size: 10.5px;
    box-shadow: none;
}}
combobox button label {{ color: {t["text_pri"]}; }}
combobox button:hover {{ border-color: {t["border_strong"]}; }}

/* High-contrast monochrome Stitch Pro Run CTA (#F3F4F6 on dark / #0F172A on light) */
.cta-btn {{
    background-image: none;
    background-color: {t["cta_bg"]};
    color: {t["cta_fg"]};
    border: none;
    border-radius: 5px;
    font-weight: 600;
    font-size: 10.5px;
    padding: 3px 11px;
    min-height: 26px;
    box-shadow: none;
}}
.cta-btn label {{ color: {t["cta_fg"]}; font-weight: 600; }}
.cta-btn:hover {{ background-color: {t["cta_hover"]}; }}

.max-btn {{
    background-image: none;
    background-color: {t["control"]};
    color: {t["accent"]};
    border: 1px solid {t["border"]};
    border-radius: 5px;
    font-weight: 600;
    font-size: 10px;
    padding: 3px 8px;
    min-height: 26px;
    box-shadow: none;
}}
.max-btn label {{ color: {t["accent"]}; font-weight: 600; }}
.max-btn:hover {{ background-color: {t["accent_soft"]}; border-color: {t["accent_bdr"]}; }}

.stop-btn {{
    background-image: none;
    background-color: {t["danger_bg"]};
    color: {t["danger"]};
    border: 1px solid {t["danger"]};
    border-radius: 5px;
    font-weight: 600;
    font-size: 10.5px;
    padding: 3px 10px;
    min-height: 26px;
}}
.stop-btn label {{ color: {t["danger"]}; font-weight: 600; }}

.md-btn {{
    background-image: none;
    background-color: {t["control"]};
    color: {t["text_sec"]};
    border: 1px solid {t["border"]};
    border-radius: 5px;
    font-weight: 500;
    font-size: 10px;
    padding: 2px 8px;
    min-height: 26px;
    box-shadow: none;
}}
.md-btn label {{ color: {t["text_sec"]}; font-weight: 500; }}
.md-btn:hover {{ border-color: {t["border_strong"]}; }}
.md-btn:hover label {{ color: {t["text_pri"]}; }}

.chip-btn {{
    background-image: none;
    background-color: {t["control"]};
    color: {t["text_sec"]};
    border: 1px solid {t["border"]};
    border-radius: 5px;
    font-size: 9.5px;
    font-weight: 500;
    padding: 3px 8px;
    min-height: 24px;
    box-shadow: none;
}}
.chip-btn label {{ color: {t["text_sec"]}; font-weight: 500; }}
.chip-btn:hover {{ border-color: {t["border_strong"]}; }}
.chip-btn.active {{
    background-color: {t["accent_soft"]};
    border-color: {t["accent_bdr"]};
}}
.chip-btn.active label {{ color: {t["accent"]}; font-weight: 600; }}

.cmd-box {{
    background-color: {t["input"]};
    border: 1px solid {t["border"]};
    border-radius: 5px;
    padding: 4px 8px;
}}
.cmd-text {{
    color: {t["text_sec"]};
    font-size: 9.5px;
}}

.results-well {{
    background-color: transparent;
    padding: 4px 0px 2px 0px;
    font-size: 10px;
}}

.procs-well {{
    background-color: {t["input"]};
    border: 1px solid {t["border"]};
    border-radius: 6px;
    padding: 6px 9px;
}}
.sec-mini-title {{
    color: {t["text_mut"]};
    font-size: 9px;
    font-weight: 600;
    letter-spacing: 0.9px;
}}
.procs-text {{
    font-size: 9.5px;
}}
"""
    return css.encode("ascii")


def run_gtk_hud(
    endpoint_url: str,
    gpu_selector: str | None,
    screenshot_path: str | None = None,
    record_gif_path: str | None = None,
    force_expanded: bool = False,
    force_pill: bool = False,
    force_theme: str | None = None,
) -> int:
    if os.environ.get("DISPLAY") and "GDK_BACKEND" not in os.environ:
        os.environ["GDK_BACKEND"] = "x11"

    import gi  # type: ignore[import-untyped]

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # type: ignore[import-untyped]

    def _rgba_to_pixbuf(data: bytes, w: int, h: int) -> Any:
        return GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(data),
            GdkPixbuf.Colorspace.RGB,
            True,
            8,
            w,
            h,
            w * 4,
        )

    class VramfitGtkWindow(Gtk.Window):
        def __init__(self) -> None:
            super().__init__(title="vramfit HUD")
            saved = load_hud_config()
            initial_url = endpoint_url or str(saved.get("endpoint_url") or "http://127.0.0.1:11434")
            auto_sec = int(saved.get("auto_unload_sec", 0))
            notify_on = bool(saved.get("notify_enabled", True))
            self.ctrl = HudController(
                endpoint_url=initial_url,
                gpu_selector=gpu_selector,
                auto_unload_enabled=auto_sec > 0,
                auto_unload_sec=auto_sec if auto_sec > 0 else 120,
                notify_enabled=notify_on,
            )

            saved_theme = str(saved.get("theme") or "dark")
            self.theme: str = force_theme if force_theme in ("dark", "light") else (saved_theme if saved_theme in ("dark", "light") else "dark")
            self.pinned: bool = bool(saved.get("pinned", True))
            self.pill_mode: bool = True if force_pill else (False if (force_expanded or record_gif_path) else bool(saved.get("pill_mode", False)))
            self.expanded: bool = True if (force_expanded or record_gif_path) else bool(saved.get("expanded", False))
            self.auto_unload_sec: int = auto_sec if auto_sec in AUTO_UNLOAD_STEPS else 0
            self.notify_enabled: bool = notify_on
            self.saved_pos = (int(saved["x"]), int(saved["y"])) if ("x" in saved and "y" in saved) else None
            self._save_timer_id: int | None = None
            self._capture_mode = bool(screenshot_path or record_gif_path)
            self._gif_frames: list[Any] = []
            self._gif_tick = 0
            self._pulse_phase = False

            self.spark_pts: collections.deque[float] = collections.deque(maxlen=44)
            self.active_report: dict[str, Any] | None = None
            self.active_cmd: str | None = None
            self.selected_gguf: str | None = None
            self.report_paths: list[Path] = []
            self._bar_w = 340
            self._bar_h = 10
            self._spark_w = 340
            self._spark_h = 28

            self.set_decorated(False)
            self.set_resizable(False)
            self.set_keep_above(self.pinned)
            self.set_app_paintable(True)
            logo_file = resolve_asset_path("logo.png")
            if logo_file is not None:
                try:
                    self.set_icon_from_file(str(logo_file))
                except GLib.Error as exc:
                    logger.debug("Could not set window icon: %s", exc)

            visual = self.get_screen().get_rgba_visual()
            if visual is not None:
                self.set_visual(visual)
            self.get_style_context().add_class("hud-win")

            self._css_provider = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_screen(
                Gdk.Screen.get_default(), self._css_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
            self._apply_theme_css()

            self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
            self.connect("button-press-event", self._on_drag_press)
            self.connect("configure-event", self._on_configure)
            self.connect("destroy", self._on_destroy)

            self._build_ui()
            self._load_reports_and_latest()
            self._trigger_model_refresh()

            self.show_all()
            self.btn_stop.set_visible(False)
            self.lbl_alert_chip.set_visible(False)
            self.cmd_box.set_visible(bool(self.active_cmd))
            self._sync_mode_visibility()
            GLib.idle_add(lambda: (self.ent_url.select_region(0, 0), self.set_focus(None), False)[2])
            if self.saved_pos is not None and not self._capture_mode:
                GLib.idle_add(self._restore_position)
            else:
                GLib.idle_add(self._snap_corner, "right")

            self._tick()
            GLib.timeout_add(500, self._tick)

            if screenshot_path:
                GLib.timeout_add(1200, self._take_screenshot_and_quit, screenshot_path)
            elif record_gif_path:
                GLib.timeout_add(300, self._capture_gif_frame, record_gif_path)

        def _tk(self) -> dict[str, str]:
            return THEME_TOKENS[self.theme]

        def _apply_theme_css(self) -> None:
            self._css_provider.load_from_data(_build_css(self.theme))

        def _toggle_theme(self, *_args: Any) -> None:
            self.theme = "light" if self.theme == "dark" else "dark"
            self._apply_theme_css()
            self._update_gpu_header_markup()
            if self.active_report is not None:
                self._render_active_report_widgets()
            self._tick()
            self._schedule_persist()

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
            if mode != "RGBA":
                return img.convert("P", palette=Image.Palette.ADAPTIVE, colors=255)
            alpha = img.split()[3]
            bg_tuple = (255, 255, 255) if self.theme == "light" else (20, 23, 28)
            rgb = Image.new("RGB", img.size, bg_tuple)
            rgb.paste(img, (0, 0), alpha)
            pal = rgb.convert("P", palette=Image.Palette.ADAPTIVE, colors=255)
            mask = Image.eval(alpha, lambda a: 255 if a <= 128 else 0)
            pal.paste(255, mask)
            return pal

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
            if self._gif_tick >= 20:
                if self._gif_frames:
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                    self._gif_frames[0].save(
                        path,
                        save_all=True,
                        append_images=self._gif_frames[1:],
                        duration=300,
                        loop=0,
                        transparency=255,
                        disposal=2,
                        optimize=True,
                    )
                self.destroy()
                return False
            return True

        def _build_ui(self) -> None:
            self.frame_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            self.frame_box.get_style_context().add_class("hud-frame")
            self.add(self.frame_box)

            # === 01: COMPACT PILL COLLAPSED MODE ===
            self.pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
            self.pill_box.get_style_context().add_class("pill-root")
            self.lbl_pill_dot = Gtk.Label(label="●")
            self.lbl_pill_dot.get_style_context().add_class("dot-live")
            self.lbl_pill_text = Gtk.Label(xalign=0)
            self.lbl_pill_text.get_style_context().add_class("mono")
            self.btn_pill_eject = self._ghost_btn("⏏", "Unload active Ollama model from VRAM", self._on_eject)
            self.btn_pill_eject.get_style_context().add_class("eject")
            self.btn_pill_eject.set_sensitive(False)
            btn_unpill = self._ghost_btn("⤢", "Expand full HUD", self._toggle_pill)
            self.pill_box.pack_start(self.lbl_pill_dot, False, False, 0)
            self.pill_box.pack_start(self.lbl_pill_text, True, True, 0)
            self.pill_box.pack_end(btn_unpill, False, False, 0)
            self.pill_box.pack_end(self.btn_pill_eject, False, False, 0)
            self.frame_box.pack_start(self.pill_box, False, False, 0)

            # === 02: FULL STITCH MINIMALIST PRO PANEL ===
            self.full_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            self.full_box.set_size_request(340, -1)
            self.frame_box.pack_start(self.full_box, True, True, 0)

            # (a) Minimal Header Bar
            sec_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
            sec_hdr.get_style_context().add_class("sec-header")
            self.lbl_dot = Gtk.Label(label="●")
            self.lbl_dot.get_style_context().add_class("dot-live")
            lbl_brand = Gtk.Label(label="VRAMFIT")
            lbl_brand.get_style_context().add_class("brand-wordmark")
            self.lbl_alert_chip = Gtk.Label(label="")
            self.lbl_alert_chip.get_style_context().add_class("mono")
            sec_hdr.pack_start(self.lbl_dot, False, False, 0)
            sec_hdr.pack_start(lbl_brand, False, False, 4)
            sec_hdr.pack_start(self.lbl_alert_chip, False, False, 2)
            sec_hdr.pack_start(Gtk.Box(), True, True, 0)

            self.btn_theme = self._ghost_btn("◐", "Switch Dark / Light theme", self._toggle_theme)
            self.btn_left = self._ghost_btn("↤", "Snap top-left", lambda *_: self._snap_corner("left"))
            self.btn_right = self._ghost_btn("↦", "Snap top-right", lambda *_: self._snap_corner("right"))
            self.btn_pin = self._ghost_btn("📌", "Always on top", self._toggle_pin)
            if self.pinned:
                self.btn_pin.get_style_context().add_class("pinned")
            self.btn_pill = self._ghost_btn("▬", "Collapse to Compact Pill", self._toggle_pill)
            self.btn_expand = self._ghost_btn("▾", "Toggle benchmark & processes drawer", self._toggle_drawer)
            btn_close = self._ghost_btn("✕", "Close", lambda *_: self.destroy())
            btn_close.get_style_context().add_class("close-btn")
            for b in (self.btn_theme, self.btn_left, self.btn_right, self.btn_pin, self.btn_pill, self.btn_expand, btn_close):
                sec_hdr.pack_start(b, False, False, 0)
            self.full_box.pack_start(sec_hdr, False, False, 0)

            # (b) Hardware Row
            sec_hw = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            sec_hw.get_style_context().add_class("sec-hw")
            self.lbl_gpu = Gtk.Label(xalign=0)
            self.lbl_gpu.get_style_context().add_class("hw-name")
            self._update_gpu_header_markup()
            self.lbl_sensors = Gtk.Label(label="", xalign=1)
            self.lbl_sensors.get_style_context().add_class("sensor-sec")
            self.lbl_sensors.get_style_context().add_class("mono")
            sec_hw.pack_start(self.lbl_gpu, True, True, 0)
            sec_hw.pack_end(self.lbl_sensors, False, False, 0)
            self.full_box.pack_start(sec_hw, False, False, 0)

            # (c) Hero VRAM Block
            sec_vram = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            sec_vram.get_style_context().add_class("sec-vram")

            vram_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            self.lbl_vram_hero = Gtk.Label(xalign=0)
            self.lbl_vram_hero.get_style_context().add_class("mono")
            self.lbl_vram_pct = Gtk.Label(xalign=1)
            self.lbl_vram_pct.get_style_context().add_class("mono")
            vram_row.pack_start(self.lbl_vram_hero, True, True, 0)
            vram_row.pack_end(self.lbl_vram_pct, False, False, 0)
            sec_vram.pack_start(vram_row, False, False, 0)

            self.img_vram_bar = Gtk.Image()
            self.img_vram_bar.set_halign(Gtk.Align.FILL)
            self.img_vram_bar.set_from_pixbuf(
                _rgba_to_pixbuf(render_vram_bar_rgba(self._bar_w, self._bar_h, 0.0, 0.0, theme=self.theme), self._bar_w, self._bar_h)
            )
            sec_vram.pack_start(self.img_vram_bar, False, False, 0)

            # Minimal stacked VRAM breakdown legend (Light Blue = Ollama, Red = Other Apps)
            self.lbl_vram_split = Gtk.Label(xalign=0)
            self.lbl_vram_split.get_style_context().add_class("mono")
            sec_vram.pack_start(self.lbl_vram_split, False, False, 0)

            self.img_spark = Gtk.Image()
            self.img_spark.set_halign(Gtk.Align.FILL)
            self.img_spark.set_from_pixbuf(
                _rgba_to_pixbuf(render_sparkline_rgba(self._spark_w, self._spark_h, [0.0, 0.0], theme=self.theme), self._spark_w, self._spark_h)
            )
            sec_vram.pack_start(self.img_spark, False, False, 0)

            mem_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            self.lbl_gtt = Gtk.Label(xalign=0)
            self.lbl_gtt.get_style_context().add_class("mono")
            self.lbl_mem_dot = Gtk.Label(label="·")
            self.lbl_mem_dot.get_style_context().add_class("muted")
            self.lbl_ram = Gtk.Label(xalign=1)
            self.lbl_ram.get_style_context().add_class("mono")
            mem_row.pack_start(self.lbl_gtt, True, True, 0)
            mem_row.pack_start(self.lbl_mem_dot, False, False, 0)
            mem_row.pack_end(self.lbl_ram, True, True, 0)
            sec_vram.pack_start(mem_row, False, False, 0)
            self.full_box.pack_start(sec_vram, False, False, 0)

            # (d) Active Ollama Model Strip
            sec_ol = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            sec_ol.get_style_context().add_class("sec-ollama")
            self.lbl_loaded = Gtk.Label(xalign=0)
            self.lbl_loaded.get_style_context().add_class("mono")
            self.lbl_loaded.set_ellipsize(3)
            self.btn_eject = self._ghost_btn("⏏", "Unload active Ollama models from VRAM", self._on_eject)
            self.btn_eject.get_style_context().add_class("eject")
            self.btn_eject.set_sensitive(False)
            sec_ol.pack_start(self.lbl_loaded, True, True, 0)
            sec_ol.pack_end(self.btn_eject, False, False, 0)
            self.full_box.pack_start(sec_ol, False, False, 0)

            # (e) 3-Column Hairline-Divided Telemetry Strip + Subtle Boxed Sweet Spot Pill
            sec_tel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            sec_tel.get_style_context().add_class("sec-telemetry")
            grid = Gtk.Grid(column_homogeneous=True, column_spacing=0)
            self.val_prefill = self._make_metric_cell(grid, 0, "PREFILL", "left")
            self.val_gen = self._make_metric_cell(grid, 1, "GEN", "mid")
            self.val_peak = self._make_metric_cell(grid, 2, "PEAK", "right")
            sec_tel.pack_start(grid, False, False, 0)

            foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            foot.get_style_context().add_class("sweet-pill")
            self.lbl_sweet = Gtk.Label(label="★ No report yet", xalign=0)
            self.lbl_sweet.get_style_context().add_class("sweet-lbl")
            self.lbl_sweet.get_style_context().add_class("mono")
            self.lbl_step = Gtk.Label(label="", xalign=1)
            self.lbl_step.get_style_context().add_class("muted")
            self.lbl_step.get_style_context().add_class("mono")
            foot.pack_start(self.lbl_sweet, True, True, 0)
            foot.pack_end(self.lbl_step, False, False, 0)
            sec_tel.pack_start(foot, False, False, 0)
            self.full_box.pack_start(sec_tel, False, False, 0)

            # (f) Expandable Drawer
            self.drawer_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
            self.drawer_box.get_style_context().add_class("sec-drawer")

            url_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            self.ent_url = Gtk.Entry()
            self.ent_url.set_text(self.ctrl.endpoint_url)
            self.ent_url.set_can_focus(True)
            self.ent_url.set_tooltip_text("LLM server URL (Ollama :11434, llama-server :8080, LM Studio :1234)")
            self.ent_url.connect("activate", self._on_apply_url)
            btn_url = Gtk.Button(label="↻")
            btn_url.set_tooltip_text("Apply URL and refresh models")
            btn_url.set_can_focus(False)
            btn_url.get_style_context().add_class("md-btn")
            btn_url.connect("clicked", self._on_apply_url)
            url_row.pack_start(self.ent_url, True, True, 0)
            url_row.pack_end(btn_url, False, False, 0)
            self.drawer_box.pack_start(url_row, False, False, 0)

            if len(self.ctrl.gpus) > 1:
                self.cmb_gpu = Gtk.ComboBoxText()
                active_g = 0
                for i, g in enumerate(self.ctrl.gpus):
                    self.cmb_gpu.append(g.id, f"GPU {i} · {short_gpu_name(g.name)} ({g.vram_total / GIB:.0f}G)")
                    if self.ctrl.gpu and g.id == self.ctrl.gpu.id:
                        active_g = i
                self.cmb_gpu.set_active(active_g)
                self.cmb_gpu.connect("changed", self._on_gpu_changed)
                self.drawer_box.pack_start(self.cmb_gpu, False, False, 0)

            # Model + GGUF picker + Preset
            row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            self.cmb_model = Gtk.ComboBoxText()
            self.cmb_model.set_hexpand(True)
            self.cmb_model.connect("changed", self._on_model_changed)
            self.btn_gguf = Gtk.Button(label="GGUF")
            self.btn_gguf.set_tooltip_text("Pick a local .gguf file to profile via llama-server")
            self.btn_gguf.set_can_focus(False)
            self.btn_gguf.get_style_context().add_class("md-btn")
            self.btn_gguf.connect("clicked", self._on_pick_gguf)
            self.cmb_preset = Gtk.ComboBoxText()
            for label in ("4K–32K", "2K–16K", "32K–64K", "Find Max"):
                self.cmb_preset.append_text(label)
            self.cmb_preset.set_active(0)
            row1.pack_start(self.cmb_model, True, True, 0)
            row1.pack_start(self.btn_gguf, False, False, 0)
            row1.pack_start(self.cmb_preset, False, False, 0)
            self.drawer_box.pack_start(row1, False, False, 0)

            # Run CTA + 1-click Max Ctx + Report selector + MD Copy
            row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            self.btn_start = Gtk.Button(label="▶ Run")
            self.btn_start.set_can_focus(False)
            self.btn_start.get_style_context().add_class("cta-btn")
            self.btn_start.connect("clicked", lambda *_: self._start_bench_with_preset(None))

            self.btn_find_max = Gtk.Button(label="⚡ Max Ctx")
            self.btn_find_max.set_tooltip_text("1-click binary search for exact max safe context")
            self.btn_find_max.set_can_focus(False)
            self.btn_find_max.get_style_context().add_class("max-btn")
            self.btn_find_max.connect("clicked", lambda *_: self._start_bench_with_preset("Find Max"))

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
            row2.pack_start(self.btn_find_max, False, False, 0)
            row2.pack_start(self.btn_stop, False, False, 0)
            row2.pack_start(self.cmb_report, True, True, 0)
            row2.pack_start(self.btn_md, False, False, 0)
            self.drawer_box.pack_start(row2, False, False, 0)

            # Ready-to-copy Optimal Launch Command strip
            self.cmd_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            self.cmd_box.get_style_context().add_class("cmd-box")
            self.lbl_cmd = Gtk.Label(xalign=0)
            self.lbl_cmd.get_style_context().add_class("mono")
            self.lbl_cmd.get_style_context().add_class("cmd-text")
            self.lbl_cmd.set_ellipsize(3)
            self.btn_copy_cmd = Gtk.Button(label="⧉ Copy")
            self.btn_copy_cmd.set_tooltip_text("Copy optimal launch command to clipboard")
            self.btn_copy_cmd.set_can_focus(False)
            self.btn_copy_cmd.get_style_context().add_class("md-btn")
            self.btn_copy_cmd.connect("clicked", self._on_copy_cmd)
            self.cmd_box.pack_start(self.lbl_cmd, True, True, 0)
            self.cmd_box.pack_end(self.btn_copy_cmd, False, False, 0)
            self.drawer_box.pack_start(self.cmd_box, False, False, 0)

            # Precision Monospace Results Table
            self.lbl_table = Gtk.Label(xalign=0, yalign=0)
            self.lbl_table.get_style_context().add_class("mono")
            self.lbl_table.get_style_context().add_class("results-well")
            self.lbl_table.set_selectable(True)
            self.drawer_box.pack_start(self.lbl_table, False, False, 0)

            # Top VRAM Processes
            procs_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            procs_box.get_style_context().add_class("procs-well")
            procs_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            lbl_pt = Gtk.Label(label="TOP VRAM PROCESSES", xalign=0)
            lbl_pt.get_style_context().add_class("sec-mini-title")
            lbl_pt.get_style_context().add_class("mono")
            btn_pref = self._ghost_btn("↻", "Refresh GPU processes", lambda *_: self.ctrl.refresh_processes_now_async())
            procs_hdr.pack_start(lbl_pt, True, True, 0)
            procs_hdr.pack_end(btn_pref, False, False, 0)
            self.lbl_procs = Gtk.Label(xalign=0, yalign=0)
            self.lbl_procs.get_style_context().add_class("mono")
            self.lbl_procs.get_style_context().add_class("procs-text")
            procs_box.pack_start(procs_hdr, False, False, 0)
            procs_box.pack_start(self.lbl_procs, False, False, 0)
            self.drawer_box.pack_start(procs_box, False, False, 0)

            # Guardrails Footer
            guard_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.btn_auto_unload = Gtk.Button(label="")
            self.btn_auto_unload.set_can_focus(False)
            self.btn_auto_unload.set_tooltip_text("Auto-unload Ollama model when GPU stays <5% idle (cycles Off / 1m / 2m / 5m)")
            self.btn_auto_unload.get_style_context().add_class("chip-btn")
            self.btn_auto_unload.connect("clicked", self._on_cycle_auto_unload)

            self.btn_notify = Gtk.Button(label="")
            self.btn_notify.set_can_focus(False)
            self.btn_notify.set_tooltip_text("Send one-shot desktop notification on VRAM >90%, GTT spillover, or high temp")
            self.btn_notify.get_style_context().add_class("chip-btn")
            self.btn_notify.connect("clicked", self._on_toggle_notify)

            guard_row.pack_start(self.btn_auto_unload, True, True, 0)
            guard_row.pack_start(self.btn_notify, True, True, 0)
            self.drawer_box.pack_start(guard_row, False, False, 0)
            self._sync_guardrail_buttons()

            self.full_box.pack_start(self.drawer_box, False, False, 0)
            self.set_focus(None)

        def _update_gpu_header_markup(self) -> None:
            t = self._tk()
            g = self.ctrl.gpu
            if g:
                safe_name = short_gpu_name(g.name).replace("&", "&amp;")
                self.lbl_gpu.set_markup(
                    f"<span foreground='{t['text_pri']}'>{safe_name}</span> "
                    f"<span foreground='{t['text_mut']}'>·</span> "
                    f"<span foreground='{t['text_sec']}'>{g.vram_total / GIB:.0f}G</span>"
                )
            else:
                self.lbl_gpu.set_text("No GPU sensor")

        def _ghost_btn(self, text: str, tooltip: str, cb: Any) -> Gtk.Button:
            b = Gtk.Button(label=text)
            b.set_tooltip_text(tooltip)
            b.set_can_focus(False)
            b.get_style_context().add_class("ghost-btn")
            b.connect("clicked", cb)
            return b

        def _make_metric_cell(self, grid: Gtk.Grid, col: int, title: str, cls: str) -> Gtk.Label:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            box.get_style_context().add_class("metric-cell")
            box.get_style_context().add_class(cls)
            k = Gtk.Label(label=title, xalign=0)
            k.get_style_context().add_class("metric-key")
            k.get_style_context().add_class("mono")
            v = Gtk.Label(xalign=0)
            v.get_style_context().add_class("mono")
            v.set_markup(f"<span foreground='{self._tk()['text_mut']}'>-</span>")
            box.pack_start(k, False, False, 0)
            box.pack_start(v, False, False, 0)
            grid.attach(box, col, 0, 1, 1)
            return v

        def _set_metric_markup(self, lbl: Gtk.Label, raw_str: str) -> None:
            t = self._tk()
            if not raw_str or raw_str == "-":
                lbl.set_markup(f"<span foreground='{t['text_mut']}'>-</span>")
                return
            parts = raw_str.split(" ", 1)
            num = parts[0]
            unit = parts[1] if len(parts) > 1 else ""
            lbl.set_markup(
                f"<span foreground='{t['text_pri']}' font='12'><b>{num}</b></span>"
                + (f" <span foreground='{t['text_sec']}' font='9'>{unit}</span>" if unit else "")
            )

        def _sync_guardrail_buttons(self) -> None:
            ctx_a = self.btn_auto_unload.get_style_context()
            if self.auto_unload_sec > 0:
                mins = self.auto_unload_sec // 60
                self.btn_auto_unload.set_label(f"⏱ Auto-Unload: {mins}m")
                ctx_a.add_class("active")
            else:
                self.btn_auto_unload.set_label("⏱ Auto-Unload: Off")
                ctx_a.remove_class("active")

            ctx_n = self.btn_notify.get_style_context()
            if self.notify_enabled:
                self.btn_notify.set_label("🔔 Spill Alerts: On")
                ctx_n.add_class("active")
            else:
                self.btn_notify.set_label("🔕 Spill Alerts: Off")
                ctx_n.remove_class("active")

        def _on_cycle_auto_unload(self, *_args: Any) -> None:
            idx = AUTO_UNLOAD_STEPS.index(self.auto_unload_sec) if self.auto_unload_sec in AUTO_UNLOAD_STEPS else 0
            self.auto_unload_sec = AUTO_UNLOAD_STEPS[(idx + 1) % len(AUTO_UNLOAD_STEPS)]
            self.ctrl.set_auto_unload(enabled=self.auto_unload_sec > 0, timeout_sec=self.auto_unload_sec or 120)
            self._sync_guardrail_buttons()
            self._schedule_persist()

        def _on_toggle_notify(self, *_args: Any) -> None:
            self.notify_enabled = not self.notify_enabled
            self.ctrl.set_notify_enabled(self.notify_enabled)
            self._sync_guardrail_buttons()
            self._schedule_persist()

        def _sync_mode_visibility(self) -> None:
            fctx = self.frame_box.get_style_context()
            if self.pill_mode:
                fctx.add_class("pill-mode")
                self.pill_box.set_visible(True)
                self.full_box.set_visible(False)
                self.ctrl.set_processes_polling(False)
                self.resize(280, 10)
            else:
                fctx.remove_class("pill-mode")
                self.pill_box.set_visible(False)
                self.full_box.set_visible(True)
                self.drawer_box.set_visible(self.expanded)
                self.ctrl.set_processes_polling(self.expanded)
                self.btn_expand.set_label("▴" if self.expanded else "▾")
                self.resize(340, 10)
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
                    "theme": self.theme,
                    "pinned": self.pinned,
                    "expanded": self.expanded,
                    "pill_mode": self.pill_mode,
                    "auto_unload_sec": self.auto_unload_sec,
                    "notify_enabled": self.notify_enabled,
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
                    x, y = clamp_position(x, y, max(win_w, 280), max(win_h, 48), geo.x, geo.y, geo.width, geo.height)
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
            x = geo.x + margin if side == "left" else geo.x + geo.width - max(win_w, 356) - margin
            self.move(x, geo.y + margin)
            self._schedule_persist()
            return False

        def _toggle_pin(self, *_args: Any) -> None:
            self.pinned = not self.pinned
            self.set_keep_above(self.pinned)
            ctx = self.btn_pin.get_style_context()
            (ctx.add_class if self.pinned else ctx.remove_class)("pinned")
            self._schedule_persist()

        def _toggle_drawer(self, *_args: Any) -> None:
            self.expanded = not self.expanded
            if self.expanded:
                self.ctrl.refresh_processes_now_async()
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
                self._update_gpu_header_markup()
                self.ctrl.refresh_processes_now_async()

        def _on_model_changed(self, combo: Gtk.ComboBoxText) -> None:
            txt = combo.get_active_text() or ""
            if not txt.startswith("[GGUF] "):
                self.selected_gguf = None

        def _on_pick_gguf(self, *_args: Any) -> None:
            dlg = Gtk.FileChooserDialog(
                title="Select GGUF model",
                parent=self,
                action=Gtk.FileChooserAction.OPEN,
            )
            dlg.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, Gtk.STOCK_OPEN, Gtk.ResponseType.OK)
            flt = Gtk.FileFilter()
            flt.set_name("GGUF models (*.gguf)")
            flt.add_pattern("*.gguf")
            dlg.add_filter(flt)
            if dlg.run() == Gtk.ResponseType.OK:
                path = dlg.get_filename()
                if path:
                    self.selected_gguf = path
                    tag = f"[GGUF] {Path(path).name}"
                    self.cmb_model.prepend_text(tag)
                    self.cmb_model.set_active(0)
            dlg.destroy()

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
            self.selected_gguf = None
            return False

        def _on_eject(self, *_args: Any) -> None:
            if self.ctrl.unload_models_async(lambda models: GLib.idle_add(self._render_loaded, models, None)):
                self.btn_eject.set_sensitive(False)
                self.btn_pill_eject.set_sensitive(False)
                self.lbl_loaded.set_markup(f"<span foreground='{self._tk()['warn']}' font='10'>Unloading VRAM...</span>")

        def _render_loaded(self, models: list[dict[str, Any]], idle_rem: int | None) -> bool:
            t = self._tk()
            if not models:
                self.lbl_loaded.set_markup(f"<span foreground='{t['text_mut']}' font='10'>VRAM idle · no loaded Ollama model</span>")
                self.btn_eject.set_sensitive(False)
                self.btn_pill_eject.set_sensitive(False)
                return False
            m = models[0]
            name = str(m.get("name") or "model").replace("&", "&amp;")
            extra = f" +{len(models) - 1}" if len(models) > 1 else ""
            gb = m["size_vram_bytes"] / GIB
            gpu_pct = m["gpu_pct"]
            idle_tag = ""
            if idle_rem is not None:
                mm, ss = divmod(idle_rem, 60)
                idle_tag = f" <span foreground='{t['text_mut']}'>·</span> <span foreground='{t['accent']}'>⏱{mm}:{ss:02d}</span>"
            if gpu_pct < 98.0:
                self.lbl_loaded.set_markup(
                    f"<span foreground='{t['warn']}'>⚠</span> "
                    f"<span foreground='{t['text_pri']}'><b>{name}{extra}</b></span> "
                    f"<span foreground='{t['text_mut']}'>·</span> "
                    f"<span foreground='{t['warn']}'>{gpu_pct:.0f}% GPU</span> "
                    f"<span foreground='{t['text_mut']}'>·</span> "
                    f"<span foreground='{t['text_pri']}'>{gb:.1f}G</span>{idle_tag}"
                )
            else:
                self.lbl_loaded.set_markup(
                    f"<span foreground='{t['ok']}'>●</span> "
                    f"<span foreground='{t['text_pri']}'><b>{name}{extra}</b></span> "
                    f"<span foreground='{t['text_mut']}'>·</span> "
                    f"<span foreground='{t['text_sec']}'>100% GPU</span> "
                    f"<span foreground='{t['text_mut']}'>·</span> "
                    f"<span foreground='{t['text_pri']}'>{gb:.1f}G</span>{idle_tag}"
                )
            self.btn_eject.set_sensitive(True)
            self.btn_pill_eject.set_sensitive(True)
            return False

        def _on_copy_md(self, *_args: Any) -> None:
            if not self.active_report:
                return
            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_text(format_markdown_report(self.active_report), -1)
            cb.store()
            self.btn_md.set_label("✓ MD")
            GLib.timeout_add(1500, lambda: (self.btn_md.set_label("MD"), False)[1])

        def _on_copy_cmd(self, *_args: Any) -> None:
            if not self.active_cmd:
                return
            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_text(self.active_cmd, -1)
            cb.store()
            self.btn_copy_cmd.set_label("✓ Copied")
            GLib.timeout_add(1500, lambda: (self.btn_copy_cmd.set_label("⧉ Copy"), False)[1])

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
            self.cmb_report.handler_unblock_by_func(self._on_report_selected)
            if self.report_paths:
                self._apply_report(self.report_paths[sel_idx])

        def _on_report_selected(self, *_args: Any) -> None:
            idx = self.cmb_report.get_active()
            if 0 <= idx < len(self.report_paths):
                self._apply_report(self.report_paths[idx])

        def _render_active_report_widgets(self) -> None:
            data = self.active_report
            if not data:
                return
            t = self._tk()
            sw = data.get("sweet_spot")
            results = data.get("results") or []
            ok_rows = [r for r in results if r.get("status") == "OK"]
            ref = sw or (ok_rows[-1] if ok_rows else None)
            if ref:
                self._set_metric_markup(self.val_prefill, fmt_tps(ref.get("prefill_tps")))
                self._set_metric_markup(self.val_gen, fmt_tps(ref.get("gen_tps")))
                self._set_metric_markup(self.val_peak, fmt_gb(ref.get("peak_vram_bytes")))
            if sw:
                self.lbl_sweet.set_markup(
                    f"<span foreground='{t['text_pri']}'>★ <b>Sweet Spot</b></span> "
                    f"<span foreground='{t['text_mut']}'>·</span> "
                    f"<span foreground='{t['text_sec']}'>ctx={sw['context']}</span> "
                    f"<span foreground='{t['text_mut']}'>·</span> "
                    f"<span foreground='{t['text_pri']}'><b>{fmt_tps(sw.get('gen_tps'))}</b></span>"
                )
            else:
                self.lbl_sweet.set_markup(f"<span foreground='{t['text_mut']}'>★ No Sweet Spot</span>")
            self.lbl_table.set_markup(format_mini_table_pango(results, sw, theme=self.theme))

        def _apply_report(self, path: Path) -> None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                logger.debug("Failed loading report %s: %s", path, exc)
                return
            self.active_report = data
            self._render_active_report_widgets()

            self.active_cmd = build_recommended_command(data)
            if self.active_cmd:
                self.lbl_cmd.set_text(self.active_cmd)
                self.lbl_cmd.set_tooltip_text(self.active_cmd)
                self.cmd_box.set_visible(True)
            else:
                self.cmd_box.set_visible(False)

        def _start_bench_with_preset(self, forced_preset: str | None) -> None:
            model = self.cmb_model.get_active_text() or "qwen3:14b"
            preset = forced_preset or (self.cmb_preset.get_active_text() or "4K–32K")
            gguf = self.selected_gguf if model.startswith("[GGUF] ") else None
            started = self.ctrl.start_bench(
                model=model,
                preset=preset,
                gguf_path=gguf,
                on_table=lambda txt: GLib.idle_add(self.lbl_table.set_text, txt),
                on_rows=lambda rows: GLib.idle_add(self.lbl_table.set_markup, format_mini_table_pango(rows, theme=self.theme)),
                on_finish=lambda rc, out_p: GLib.idle_add(self._on_bench_finished, rc, out_p),
            )
            if started:
                self.btn_start.set_visible(False)
                self.btn_find_max.set_visible(False)
                self.btn_stop.set_visible(True)
                self.lbl_table.set_markup(f"<span foreground='{self._tk()['accent']}'>Running {model} ({preset})...</span>")

        def _on_bench_finished(self, _rc: int, out_path: Path) -> bool:
            self.btn_stop.set_visible(False)
            self.btn_start.set_visible(True)
            self.btn_find_max.set_visible(True)
            if out_path.is_file():
                self._load_reports_and_latest(select_name=out_path.name)
            return False

        def _apply_alert_pulse(self, alert: AlertStatus) -> None:
            fctx = self.frame_box.get_style_context()
            cctx = self.lbl_alert_chip.get_style_context()
            for c in ("alert-warn", "alert-crit", "pulse"):
                fctx.remove_class(c)
            for c in ("alert-chip-warn", "alert-chip-crit"):
                cctx.remove_class(c)

            if alert.level == "ok":
                self.lbl_alert_chip.set_visible(False)
                return

            self._pulse_phase = not self._pulse_phase
            if alert.level == "crit":
                fctx.add_class("alert-crit")
                cctx.add_class("alert-chip-crit")
            else:
                fctx.add_class("alert-warn")
                cctx.add_class("alert-chip-warn")
            if self._pulse_phase:
                fctx.add_class("pulse")
            self.lbl_alert_chip.set_text(alert.badge)
            self.lbl_alert_chip.set_tooltip_text(alert.detail)
            self.lbl_alert_chip.set_visible(True)

        def _tick(self) -> bool:
            t = self._tk()
            st = self.ctrl.snapshot()
            gpu_snap, ram_snap = st.gpu_snap, st.ram_snap
            alert = st.alert
            self._apply_alert_pulse(alert)

            pct_str = "-"
            used_short = "-"
            temp_short = ""
            pwr_short = ""
            if gpu_snap is not None and gpu_snap.vram_total > 0:
                used_g = gpu_snap.vram_used / GIB
                tot_g = gpu_snap.vram_total / GIB
                pct = (gpu_snap.vram_used / gpu_snap.vram_total) * 100.0
                pct_str = f"{pct:.1f}%"
                used_short = f"{used_g:.1f}/{tot_g:.1f} GB"
                pct_col = t["danger"] if (pct >= 92 or alert.level == "crit") else (t["warn"] if (pct >= 85 or alert.level == "warn") else t["text_pri"])
                self.lbl_vram_hero.set_markup(
                    f"<span foreground='{t['text_pri']}' font='14'><b>{used_g:.2f}</b></span>"
                    f" <span foreground='{t['text_sec']}' font='10.5'>/ {tot_g:.2f} GB</span>"
                )
                self.lbl_vram_pct.set_markup(f"<span foreground='{pct_col}' font='12'><b>{pct_str}</b></span>")

                # Match full inner card width edge-to-edge dynamically
                alloc_w = self.full_box.get_allocated_width()
                target_w = max(310, alloc_w - 30) if alloc_w > 320 else self._bar_w
                self._bar_w = target_w
                self._spark_w = target_w

                if not self.spark_pts:
                    self.spark_pts.extend([pct] * 44)
                else:
                    self.spark_pts.append(pct)

                ollama_vram = sum(int(m.get("size_vram_bytes") or 0) for m in st.loaded_models)
                llm_vram = min(gpu_snap.vram_used, ollama_vram)
                other_vram = max(0, gpu_snap.vram_used - llm_vram)
                free_vram = max(0, gpu_snap.vram_total - gpu_snap.vram_used)
                llm_pct = (llm_vram / gpu_snap.vram_total) * 100.0
                blue_hex = "#38bdf8" if self.theme == "light" else "#58a6ff"
                red_hex = "#ef4444" if self.theme == "light" else "#f85149"

                self.img_vram_bar.set_from_pixbuf(
                    _rgba_to_pixbuf(
                        render_vram_bar_rgba(self._bar_w, self._bar_h, pct, llm_pct=llm_pct, theme=self.theme),
                        self._bar_w,
                        self._bar_h,
                    )
                )
                self.lbl_vram_split.set_markup(
                    f"<span foreground='{blue_hex}' font='8.5'>●</span> "
                    f"<span foreground='{t['text_sec']}' font='8.5'>Ollama</span> "
                    f"<span foreground='{t['text_pri']}' font='8.5'>{llm_vram / GIB:.1f}G</span>"
                    f"  <span foreground='{red_hex}' font='8.5'>●</span> "
                    f"<span foreground='{t['text_sec']}' font='8.5'>Other</span> "
                    f"<span foreground='{t['text_pri']}' font='8.5'>{other_vram / GIB:.1f}G</span>"
                    f"  <span foreground='{t['text_mut']}' font='8.5'>· Free {free_vram / GIB:.1f}G</span>"
                )
                self.img_spark.set_from_pixbuf(
                    _rgba_to_pixbuf(
                        render_sparkline_rgba(self._spark_w, self._spark_h, list(self.spark_pts), alert_level=alert.level, theme=self.theme),
                        self._spark_w,
                        self._spark_h,
                    )
                )

                sens = []
                if gpu_snap.temp_c is not None:
                    temp_short = f"{gpu_snap.temp_c:.0f}°C"
                    sens.append(temp_short)
                if gpu_snap.power_w is not None:
                    pwr_short = f"{gpu_snap.power_w:.0f}W"
                    sens.append(pwr_short)
                if gpu_snap.gpu_util_pct is not None:
                    sens.append(f"{gpu_snap.gpu_util_pct:.0f}%")
                self.lbl_sensors.set_text(" · ".join(sens))

            if gpu_snap is not None and gpu_snap.gtt_used is not None:
                gtt_col = t["warn"] if alert.badge == "SPILLOVER" else t["text_pri"]
                self.lbl_gtt.set_markup(
                    f"<span foreground='{t['text_sec']}' font='9.5'>GTT</span> "
                    f"<span foreground='{gtt_col}' font='9.5'>{gpu_snap.gtt_used / GIB:.2f} GB</span>"
                )
                self.lbl_mem_dot.set_visible(True)
            else:
                self.lbl_gtt.set_text("")
                self.lbl_mem_dot.set_visible(False)

            if ram_snap is not None:
                self.lbl_ram.set_markup(
                    f"<span foreground='{t['text_sec']}' font='9.5'>RAM</span> "
                    f"<span foreground='{t['text_pri']}' font='9.5'>{ram_snap.used / GIB:.1f}/{ram_snap.total / GIB:.1f} GB</span>"
                )

            # Compact Pill single-row readout
            pill_parts = [f"<span foreground='{t['text_pri']}'><b>{used_short}</b></span>"]
            if temp_short:
                t_col = t["danger"] if (gpu_snap and gpu_snap.temp_c and gpu_snap.temp_c >= 88) else t["text_sec"]
                pill_parts.append(f"<span foreground='{t_col}'>{temp_short}</span>")
            if pwr_short:
                pill_parts.append(f"<span foreground='{t['text_sec']}'>{pwr_short}</span>")
            if st.loaded_models:
                m_name = str(st.loaded_models[0].get("name") or "")[:16].replace("&", "&amp;")
                pill_parts.append(f"<span foreground='{t['text_pri']}'>{m_name}</span>")
            elif alert.level != "ok":
                a_col = t["danger"] if alert.level == "crit" else t["warn"]
                pill_parts.append(f"<span foreground='{a_col}'><b>{alert.badge}</b></span>")
            else:
                pill_parts.append(f"<span foreground='{t['text_mut']}'>idle</span>")
            self.lbl_pill_text.set_markup(f" <span foreground='{t['text_mut']}'>|</span> ".join(pill_parts))

            self._render_loaded(st.loaded_models, st.idle_remaining_sec)

            if self.expanded:
                self.lbl_procs.set_markup(format_vram_processes_pango(st.top_processes, theme=self.theme))

            for dot in (self.lbl_dot, self.lbl_pill_dot):
                dctx = dot.get_style_context()
                for c in ("dot-live", "dot-run", "dot-err"):
                    dctx.remove_class(c)
                if alert.level == "crit" or st.run_state == "error":
                    dctx.add_class("dot-err")
                elif alert.level == "warn" or st.run_state == "running":
                    dctx.add_class("dot-run")
                else:
                    dctx.add_class("dot-live")

            if st.run_state == "running":
                self.lbl_step.set_text(st.current_step)
                if st.latest_metric:
                    self._set_metric_markup(self.val_prefill, st.latest_metric.get("prefill", "-"))
                    self._set_metric_markup(self.val_gen, st.latest_metric.get("gen", "-"))
                    self._set_metric_markup(self.val_peak, st.latest_metric.get("peak", "-"))
            else:
                self.lbl_step.set_text("")
            return True

        def _on_destroy(self, *_args: Any) -> None:
            if not self._capture_mode:
                self._persist_now()
            self.ctrl.shutdown()
            Gtk.main_quit()

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    VramfitGtkWindow()
    Gtk.main()
    return 0
