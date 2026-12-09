"""Cross-platform Tkinter floating desktop HUD view with full Linux GTK3 parity."""

from __future__ import annotations

import collections
import ctypes
import json
import logging
import platform
from pathlib import Path
from typing import Any, Callable

from . import GIB, MIB
from .hardware import VramProcess
from .hud_common import (
    build_recommended_command,
    clamp_position,
    list_json_reports,
    load_hud_config,
    resolve_asset_path,
    save_hud_config,
    short_gpu_name,
)
from .hud_controller import HudController
from .hud_graphics import render_sparkline_rgba, render_vram_bar_rgba, rgba_to_ppm
from .reports import fmt_gb, fmt_tps, format_markdown_report

logger = logging.getLogger(__name__)

AUTO_UNLOAD_STEPS = (0, 60, 120, 300)

TK_THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "panel": "#14171c",
        "canvas": "#0e1014",
        "ol_bg": "#181c22",
        "control": "#1b1f26",
        "input": "#14161a",
        "hover": "#232832",
        "border": "#262b33",
        "border_strong": "#323842",
        "border_subtle": "#22262e",
        "text_pri": "#f3f4f6",
        "text_sec": "#8b949e",
        "text_mut": "#6e7681",
        "accent": "#58a6ff",
        "accent_soft": "#192638",
        "accent_bdr": "#2b4f7c",
        "llm_dot": "#58a6ff",
        "other_dot": "#f85149",
        "cta_bg": "#f3f4f6",
        "cta_hover": "#ffffff",
        "cta_fg": "#0e1014",
        "ok": "#3fb950",
        "warn": "#d29922",
        "warn_bg": "#2e2412",
        "warn_pulse": "#fbbf24",
        "danger": "#f85149",
        "danger_bg": "#331719",
        "danger_pulse": "#f87171",
        "row_hl": "#1b1f26",
        "sel_bg": "#23436e",
    },
    "light": {
        "panel": "#ffffff",
        "canvas": "#f8fafc",
        "ol_bg": "#f8fafc",
        "control": "#f1f5f9",
        "input": "#ffffff",
        "hover": "#e2e8f0",
        "border": "#e2e8f0",
        "border_strong": "#cbd5e1",
        "border_subtle": "#e2e8f0",
        "text_pri": "#0f172a",
        "text_sec": "#475569",
        "text_mut": "#64748b",
        "accent": "#2563eb",
        "accent_soft": "#eff6ff",
        "accent_bdr": "#93c5fd",
        "llm_dot": "#38bdf8",
        "other_dot": "#ef4444",
        "cta_bg": "#0f172a",
        "cta_hover": "#1e293b",
        "cta_fg": "#ffffff",
        "ok": "#16a34a",
        "warn": "#d97706",
        "warn_bg": "#fef3c7",
        "warn_pulse": "#f59e0b",
        "danger": "#dc2626",
        "danger_bg": "#fee2e2",
        "danger_pulse": "#ef4444",
        "row_hl": "#f1f5f9",
        "sel_bg": "#bfdbfe",
    },
}


def _enable_windows_dpi_awareness() -> None:
    """Enable crisp HiDPI rendering on Windows 10/11 before creating the Tk root."""
    if platform.system() != "Windows":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            pass


def _style_windows_borderless_window(root: Any) -> None:
    """Keep borderless window visible in Windows Taskbar/Alt+Tab and enable Win11 rounded corners."""
    if platform.system() != "Windows":
        return
    try:
        GWL_EXSTYLE = -20
        WS_EX_APPWINDOW = 0x00040000
        WS_EX_TOOLWINDOW = 0x00000080
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        root.update_idletasks()
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style = (style & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        try:
            # Windows 11 native subtle rounded corners (no-op on Windows 10)
            DWMWA_WINDOW_CORNER_PREFERENCE = 33
            DWMWCP_ROUND = 2
            pref = ctypes.c_int(DWMWCP_ROUND)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(  # type: ignore[attr-defined]
                hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref)
            )
        except (AttributeError, OSError):
            pass
        root.withdraw()
        root.after(10, root.deiconify)
    except (AttributeError, OSError) as exc:
        logger.debug("Unable to apply Windows window styling: %s", exc)


def _ui_fonts() -> tuple[str, str]:
    sys_name = platform.system()
    if sys_name == "Windows":
        return "Segoe UI", "Consolas"
    if sys_name == "Darwin":
        return "Helvetica Neue", "Menlo"
    return "TkDefaultFont", "TkFixedFont"


def _fmt_proc_mem(vram_bytes: int) -> str:
    if vram_bytes >= GIB:
        return f"{vram_bytes / GIB:.2f}G"
    return f"{vram_bytes / MIB:.0f}M"


def run_tk_hud(
    endpoint_url: str,
    gpu_selector: str | None,
    force_expanded: bool = False,
    force_pill: bool = False,
    force_theme: str | None = None,
) -> int:
    _enable_windows_dpi_awareness()
    import tkinter as tk
    from tkinter import filedialog, ttk

    ui_font, mono_font = _ui_fonts()

    class _Tooltip:
        """Minimal theme-aware hover tooltip matching GTK tooltips."""

        def __init__(self, widget: Any, text_fn: Callable[[], str], pal_fn: Callable[[], dict[str, str]]) -> None:
            self.widget = widget
            self.text_fn = text_fn
            self.pal_fn = pal_fn
            self._after_id: str | None = None
            self._tip: tk.Toplevel | None = None
            widget.bind("<Enter>", self._schedule, add="+")
            widget.bind("<Leave>", self._hide, add="+")
            widget.bind("<ButtonPress>", self._hide, add="+")

        def _schedule(self, _ev: Any = None) -> None:
            self._cancel()
            try:
                self._after_id = self.widget.after(450, self._show)
            except tk.TclError:
                pass

        def _cancel(self) -> None:
            if self._after_id is not None:
                try:
                    self.widget.after_cancel(self._after_id)
                except tk.TclError:
                    pass
                self._after_id = None

        def _show(self) -> None:
            self._after_id = None
            txt = self.text_fn()
            if not txt:
                return
            try:
                p = self.pal_fn()
                tip = tk.Toplevel(self.widget)
                tip.wm_overrideredirect(True)
                tip.attributes("-topmost", True)
                x = self.widget.winfo_rootx() + 6
                y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
                tip.wm_geometry(f"+{x}+{y}")
                frm = tk.Frame(tip, bg=p["border_strong"], padx=1, pady=1)
                frm.pack()
                tk.Label(
                    frm,
                    text=txt,
                    bg=p["canvas"],
                    fg=p["text_pri"],
                    padx=7,
                    pady=3,
                    font=(ui_font, 8),
                    justify="left",
                ).pack()
                self._tip = tip
            except tk.TclError:
                self._tip = None

        def _hide(self, _ev: Any = None) -> None:
            self._cancel()
            if self._tip is not None:
                try:
                    self._tip.destroy()
                except tk.TclError:
                    pass
                self._tip = None

    class VramfitTkHud:
        def __init__(self) -> None:
            saved = load_hud_config()
            self.theme: str = (
                force_theme
                if force_theme in ("dark", "light")
                else ("light" if saved.get("theme") == "light" else "dark")
            )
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

            self.pinned: bool = bool(saved.get("pinned", True))
            self.pill_mode: bool = True if force_pill else (False if force_expanded else bool(saved.get("pill_mode", False)))
            self.expanded: bool = True if force_expanded else bool(saved.get("expanded", False))
            if force_pill:
                self.expanded = False

            self.auto_unload_sec: int = auto_sec if auto_sec in AUTO_UNLOAD_STEPS else 0
            self.notify_enabled: bool = notify_on
            self.saved_pos = (int(saved["x"]), int(saved["y"])) if ("x" in saved and "y" in saved) else None
            self.spark_pts: collections.deque[float] = collections.deque(maxlen=44)
            self.active_report: dict[str, Any] | None = None
            self.active_cmd: str | None = None
            self.selected_gguf: str | None = None
            self.report_paths: list[Path] = []
            self._gpu_label_to_id: dict[str, str] = {}
            self._alive = True
            self._pulse_phase = False
            self._drag_off_x = 0
            self._drag_off_y = 0
            self._last_alert_level = "ok"
            self._last_alert_detail = ""
            self._bar_w = 326
            self._bar_h = 10
            self._spark_w = 326
            self._spark_h = 28
            self._img_vram_bar: tk.PhotoImage | None = None
            self._img_spark: tk.PhotoImage | None = None
            self._tooltips: list[_Tooltip] = []

            self.root = tk.Tk()
            self.root.title("vramfit HUD")
            self.root.resizable(False, False)
            ico = resolve_asset_path("logo.ico")
            if ico is not None:
                try:
                    self.root.iconbitmap(default=str(ico))
                except tk.TclError:
                    pass
            self.root.overrideredirect(True)
            self.root.attributes("-topmost", self.pinned)
            self.root.protocol("WM_DELETE_WINDOW", self._close)

            self.style = ttk.Style(self.root)
            try:
                self.style.theme_use("clam")
            except tk.TclError:
                pass

            self._build_ui()
            self._apply_theme()
            self._load_reports_and_latest()
            self._trigger_model_refresh()
            self._sync_mode_visibility(preserve_pos=False)

            self.root.update_idletasks()
            if self.saved_pos is not None:
                cx, cy = clamp_position(
                    self.saved_pos[0],
                    self.saved_pos[1],
                    max(self.root.winfo_reqwidth(), 280),
                    max(self.root.winfo_reqheight(), 48),
                    0,
                    0,
                    self.root.winfo_screenwidth(),
                    self.root.winfo_screenheight(),
                )
                self.root.geometry(f"+{cx}+{cy}")
            else:
                self._snap_corner("right")

            _style_windows_borderless_window(self.root)
            self._tick()

        @property
        def _pal(self) -> dict[str, str]:
            return TK_THEMES[self.theme]

        def _schedule_ui(self, fn: Callable[[], None]) -> None:
            if not self._alive:
                return
            try:
                self.root.after(0, fn)
            except (tk.TclError, RuntimeError):
                pass

        def _add_tooltip(self, widget: Any, text: str | Callable[[], str]) -> None:
            fn = text if callable(text) else (lambda t=text: t)
            self._tooltips.append(_Tooltip(widget, fn, lambda: self._pal))

        def _bind_drag(self, widget: Any) -> None:
            widget.bind("<ButtonPress-1>", self._start_drag, add="+")
            widget.bind("<B1-Motion>", self._do_drag, add="+")
            widget.bind("<ButtonRelease-1>", lambda _e: self._persist(), add="+")

        def _attach_hover(
            self,
            btn: tk.Button,
            bg_normal: Callable[[], str],
            bg_hover: Callable[[], str],
            fg_normal: Callable[[], str],
            fg_hover: Callable[[], str],
            border_frame: tk.Frame | None = None,
            bdr_normal: Callable[[], str] | None = None,
            bdr_hover: Callable[[], str] | None = None,
        ) -> None:
            def on_enter(_ev: Any) -> None:
                if str(btn["state"]) == "disabled":
                    return
                btn.configure(bg=bg_hover(), fg=fg_hover())
                if border_frame is not None and bdr_hover is not None:
                    border_frame.configure(bg=bdr_hover())

            def on_leave(_ev: Any) -> None:
                btn.configure(bg=bg_normal(), fg=fg_normal())
                if border_frame is not None and bdr_normal is not None:
                    border_frame.configure(bg=bdr_normal())

            btn.bind("<Enter>", on_enter, add="+")
            btn.bind("<Leave>", on_leave, add="+")

        def _make_bordered_btn(
            self,
            parent: tk.Widget,
            text: str,
            cmd: Callable[[], None],
            font_spec: tuple[Any, ...],
            padx: int = 8,
            pady: int = 2,
        ) -> tuple[tk.Frame, tk.Button]:
            wrap = tk.Frame(parent, padx=1, pady=1)
            btn = tk.Button(
                wrap,
                text=text,
                command=cmd,
                relief="flat",
                bd=0,
                highlightthickness=0,
                padx=padx,
                pady=pady,
                cursor="hand2",
                font=font_spec,
            )
            btn.pack(fill="both", expand=True)
            return wrap, btn

        def _build_ui(self) -> None:
            p = self._pal
            self.outer = tk.Frame(self.root, bg=p["border_strong"], padx=1, pady=1)
            self.outer.pack(fill="both", expand=True)
            self.rim = tk.Frame(self.outer, bg=p["panel"], padx=0, pady=0)
            self.rim.pack(fill="both", expand=True)

            # === 01: COMPACT PILL MODE ===
            self.pill_frame = tk.Frame(self.rim, padx=12, pady=6)
            self.lbl_pill_dot = tk.Label(self.pill_frame, text="●", font=(ui_font, 9))
            self.lbl_pill_dot.pack(side="left", padx=(0, 6))
            self.pill_readout = tk.Frame(self.pill_frame)
            self.pill_readout.pack(side="left", fill="x", expand=True)
            self.lbl_pill_vram = tk.Label(self.pill_readout, text="-", font=(mono_font, 9, "bold"))
            self.lbl_pill_vram.pack(side="left")
            self.lbl_pill_meta = tk.Label(self.pill_readout, text=" | idle", font=(mono_font, 9))
            self.lbl_pill_meta.pack(side="left")

            self.btn_pill_expand = tk.Button(
                self.pill_frame,
                text="↗",
                command=self._toggle_pill,
                relief="flat",
                bd=0,
                highlightthickness=0,
                padx=5,
                pady=1,
                cursor="hand2",
                font=(ui_font, 9, "bold"),
            )
            self.btn_pill_expand.pack(side="right", padx=(2, 0))
            self._add_tooltip(self.btn_pill_expand, "Expand full HUD")
            self._attach_hover(
                self.btn_pill_expand,
                lambda: self._pal["panel"],
                lambda: self._pal["hover"],
                lambda: self._pal["text_mut"],
                lambda: self._pal["text_pri"],
            )

            self.btn_pill_eject = tk.Button(
                self.pill_frame,
                text="Eject",
                command=self._on_eject,
                relief="flat",
                bd=0,
                highlightthickness=0,
                padx=6,
                pady=1,
                state="disabled",
                cursor="hand2",
                font=(mono_font, 8, "bold"),
            )
            self.btn_pill_eject.pack(side="right", padx=(8, 2))
            self._add_tooltip(self.btn_pill_eject, "Unload active Ollama model from VRAM")
            self._attach_hover(
                self.btn_pill_eject,
                lambda: self._pal["panel"],
                lambda: self._pal["hover"],
                lambda: self._pal["text_sec"],
                lambda: self._pal["text_pri"],
            )

            # === 02: FULL FLOATING HUD PANEL ===
            self.body = tk.Frame(self.rim)
            self.dividers: list[tk.Frame] = []

            def add_divider() -> tk.Frame:
                d = tk.Frame(self.body, height=1)
                d.pack(fill="x")
                self.dividers.append(d)
                return d

            # (a) Minimal Header Bar
            self.sec_hdr = tk.Frame(self.body, padx=14, pady=8)
            self.sec_hdr.pack(fill="x")
            self.lbl_dot = tk.Label(self.sec_hdr, text="●", font=(ui_font, 9))
            self.lbl_dot.pack(side="left")
            self.lbl_brand = tk.Label(self.sec_hdr, text="VRAMFIT", font=(ui_font, 9, "bold"))
            self.lbl_brand.pack(side="left", padx=(6, 6))
            self.alert_chip_wrap = tk.Frame(self.sec_hdr, padx=1, pady=1)
            self.lbl_alert_chip = tk.Label(self.alert_chip_wrap, text="", padx=5, pady=0, font=(mono_font, 8, "bold"))
            self.lbl_alert_chip.pack()
            self._add_tooltip(self.lbl_alert_chip, lambda: self._last_alert_detail)

            self.header_buttons: list[tuple[str, tk.Button]] = []
            for key, txt, tip, cmd in (
                ("close", "×", "Close", self._close),
                ("expand", "▴" if self.expanded else "▾", "Toggle benchmark & processes drawer", self._toggle_drawer),
                ("pill", "—", "Collapse to Compact Pill", self._toggle_pill),
                ("pin", "Pin", "Always on top", self._toggle_pin),
                ("right", "→", "Snap top-right", lambda: self._snap_corner("right")),
                ("left", "←", "Snap top-left", lambda: self._snap_corner("left")),
                ("theme", "◐", "Switch Dark / Light theme", self._toggle_theme),
            ):
                b = tk.Button(
                    self.sec_hdr,
                    text=txt,
                    command=cmd,
                    relief="flat",
                    bd=0,
                    highlightthickness=0,
                    padx=5,
                    pady=1,
                    cursor="hand2",
                    font=(ui_font, 8 if key == "pin" else 9, "bold" if key in ("close", "pin") else "normal"),
                )
                b.pack(side="right", padx=1)
                self._add_tooltip(b, tip)
                self.header_buttons.append((key, b))
                if key == "close":
                    self._attach_hover(
                        b,
                        lambda: self._pal["panel"],
                        lambda: self._pal["danger_bg"],
                        lambda: self._pal["text_mut"],
                        lambda: self._pal["danger"],
                    )
                elif key == "pin":
                    self._attach_hover(
                        b,
                        lambda: self._pal["panel"],
                        lambda: self._pal["hover"],
                        lambda: self._pal["accent"] if self.pinned else self._pal["text_mut"],
                        lambda: self._pal["accent"] if self.pinned else self._pal["text_pri"],
                    )
                    self.btn_pin = b
                else:
                    self._attach_hover(
                        b,
                        lambda: self._pal["panel"],
                        lambda: self._pal["hover"],
                        lambda: self._pal["text_mut"],
                        lambda: self._pal["text_pri"],
                    )
                    if key == "expand":
                        self.btn_expand = b
                    elif key == "theme":
                        self.btn_theme = b

            add_divider()

            # (b) Hardware Row
            self.sec_hw = tk.Frame(self.body, padx=14, pady=7)
            self.sec_hw.pack(fill="x")
            self.hw_left = tk.Frame(self.sec_hw)
            self.hw_left.pack(side="left", fill="x", expand=True)
            self.lbl_gpu_name = tk.Label(self.hw_left, text="", font=(ui_font, 9, "bold"))
            self.lbl_gpu_name.pack(side="left")
            self.lbl_gpu_dot = tk.Label(self.hw_left, text="", font=(ui_font, 9))
            self.lbl_gpu_dot.pack(side="left")
            self.lbl_gpu_cap = tk.Label(self.hw_left, text="", font=(ui_font, 9))
            self.lbl_gpu_cap.pack(side="left")
            self._update_gpu_header()
            self.lbl_sensors = tk.Label(self.sec_hw, text="", font=(mono_font, 9))
            self.lbl_sensors.pack(side="right")

            add_divider()

            # (c) Hero VRAM Block
            self.sec_vram = tk.Frame(self.body, padx=14, pady=10)
            self.sec_vram.pack(fill="x")

            self.vrow = tk.Frame(self.sec_vram)
            self.vrow.pack(fill="x", pady=(0, 6))
            self.vram_left = tk.Frame(self.vrow)
            self.vram_left.pack(side="left")
            self.lbl_vram_used = tk.Label(self.vram_left, text="-", font=(mono_font, 14, "bold"))
            self.lbl_vram_used.pack(side="left", anchor="s")
            self.lbl_vram_tot = tk.Label(self.vram_left, text="", font=(mono_font, 10))
            self.lbl_vram_tot.pack(side="left", anchor="s", padx=(4, 0), pady=(0, 2))
            self.lbl_vram_pct = tk.Label(self.vrow, text="-", font=(mono_font, 12, "bold"))
            self.lbl_vram_pct.pack(side="right", anchor="s")

            # Pixel-identical rounded stacked VRAM bar (render_vram_bar_rgba -> PPM)
            self.lbl_vram_bar_img = tk.Label(self.sec_vram, bd=0, highlightthickness=0)
            self.lbl_vram_bar_img.pack(fill="x", pady=(0, 5))

            # Color-coded stacked VRAM legend
            self.split_row = tk.Frame(self.sec_vram)
            self.split_row.pack(fill="x", pady=(0, 6))
            self.lbl_dot_llm = tk.Label(self.split_row, text="●", font=(ui_font, 8))
            self.lbl_dot_llm.pack(side="left")
            self.lbl_txt_llm = tk.Label(self.split_row, text=" Ollama ", font=(mono_font, 8))
            self.lbl_txt_llm.pack(side="left")
            self.lbl_val_llm = tk.Label(self.split_row, text="0.0G", font=(mono_font, 8, "bold"))
            self.lbl_val_llm.pack(side="left", padx=(0, 10))

            self.lbl_dot_oth = tk.Label(self.split_row, text="●", font=(ui_font, 8))
            self.lbl_dot_oth.pack(side="left")
            self.lbl_txt_oth = tk.Label(self.split_row, text=" Other ", font=(mono_font, 8))
            self.lbl_txt_oth.pack(side="left")
            self.lbl_val_oth = tk.Label(self.split_row, text="0.0G", font=(mono_font, 8, "bold"))
            self.lbl_val_oth.pack(side="left", padx=(0, 10))

            self.lbl_val_free = tk.Label(self.split_row, text="· Free -", font=(mono_font, 8))
            self.lbl_val_free.pack(side="left")

            # Pixel-identical gradient oscilloscope sparkline (render_sparkline_rgba -> PPM)
            self.lbl_spark_img = tk.Label(self.sec_vram, bd=0, highlightthickness=0)
            self.lbl_spark_img.pack(fill="x", pady=(0, 6))

            # GTT / Shared + RAM split row
            self.mem_row = tk.Frame(self.sec_vram)
            self.mem_row.pack(fill="x")
            self.gtt_box = tk.Frame(self.mem_row)
            self.gtt_box.pack(side="left")
            self.lbl_gtt_key = tk.Label(self.gtt_box, text="", font=(mono_font, 8))
            self.lbl_gtt_key.pack(side="left")
            self.lbl_gtt_val = tk.Label(self.gtt_box, text="", font=(mono_font, 8))
            self.lbl_gtt_val.pack(side="left")

            self.lbl_mem_dot = tk.Label(self.mem_row, text="", font=(mono_font, 8))
            self.lbl_mem_dot.pack(side="left", expand=True)

            self.ram_box = tk.Frame(self.mem_row)
            self.ram_box.pack(side="right")
            self.lbl_ram_key = tk.Label(self.ram_box, text="RAM ", font=(mono_font, 8))
            self.lbl_ram_key.pack(side="left")
            self.lbl_ram_val = tk.Label(self.ram_box, text="-", font=(mono_font, 8))
            self.lbl_ram_val.pack(side="left")

            add_divider()

            # (d) Active Ollama Model Strip
            self.sec_ol = tk.Frame(self.body, padx=14, pady=7)
            self.sec_ol.pack(fill="x")
            self.ol_left = tk.Frame(self.sec_ol)
            self.ol_left.pack(side="left", fill="x", expand=True)
            self.lbl_ol_dot = tk.Label(self.ol_left, text="", font=(ui_font, 9))
            self.lbl_ol_dot.pack(side="left")
            self.lbl_ol_name = tk.Label(self.ol_left, text="VRAM idle · no loaded Ollama model", font=(mono_font, 9))
            self.lbl_ol_name.pack(side="left")
            self.lbl_ol_meta = tk.Label(self.ol_left, text="", font=(mono_font, 8))
            self.lbl_ol_meta.pack(side="left")
            self.lbl_ol_idle = tk.Label(self.ol_left, text="", font=(mono_font, 8))
            self.lbl_ol_idle.pack(side="left")

            self.btn_eject = tk.Button(
                self.sec_ol,
                text="Eject",
                command=self._on_eject,
                relief="flat",
                bd=0,
                highlightthickness=0,
                padx=6,
                pady=1,
                state="disabled",
                cursor="hand2",
                font=(mono_font, 8, "bold"),
            )
            self.btn_eject.pack(side="right")
            self._add_tooltip(self.btn_eject, "Unload active Ollama models from VRAM")
            self._attach_hover(
                self.btn_eject,
                lambda: self._pal["ol_bg"],
                lambda: self._pal["hover"],
                lambda: self._pal["text_sec"],
                lambda: self._pal["text_pri"],
            )

            add_divider()

            # (e) 3-Column Hairline-Divided Telemetry Strip + Boxed Sweet Spot Pill
            self.sec_tel = tk.Frame(self.body, padx=14, pady=10)
            self.sec_tel.pack(fill="x")

            self.srow = tk.Frame(self.sec_tel)
            self.srow.pack(fill="x")
            self.stat_cells: list[tuple[tk.Frame, tk.Label, tk.Frame, tk.Label, tk.Label]] = []
            self.stat_vdivs: list[tk.Frame] = []
            self.val_prefill = self._make_stat_cell(self.srow, "PREFILL", pad_left=0)
            self._add_vdiv(self.srow)
            self.val_gen = self._make_stat_cell(self.srow, "GEN", pad_left=10)
            self._add_vdiv(self.srow)
            self.val_peak = self._make_stat_cell(self.srow, "PEAK", pad_left=10)

            self.sweet_wrap = tk.Frame(self.sec_tel, padx=1, pady=1)
            self.sweet_wrap.pack(fill="x", pady=(9, 0))
            self.sweet_pill = tk.Frame(self.sweet_wrap, padx=9, pady=5)
            self.sweet_pill.pack(fill="x")
            self.lbl_sweet_star = tk.Label(self.sweet_pill, text="★ ", font=(mono_font, 8, "bold"))
            self.lbl_sweet_star.pack(side="left")
            self.lbl_sweet_title = tk.Label(self.sweet_pill, text="No report yet", font=(mono_font, 8))
            self.lbl_sweet_title.pack(side="left")
            self.lbl_sweet_ctx = tk.Label(self.sweet_pill, text="", font=(mono_font, 8))
            self.lbl_sweet_ctx.pack(side="left")
            self.lbl_sweet_gen = tk.Label(self.sweet_pill, text="", font=(mono_font, 8, "bold"))
            self.lbl_sweet_gen.pack(side="left")
            self.lbl_step = tk.Label(self.sweet_pill, text="", font=(mono_font, 8))
            self.lbl_step.pack(side="right")

            self.drawer_div = add_divider()

            # (f) Recessed Expandable Drawer
            self.drawer = tk.Frame(self.body, padx=14, pady=10)

            # URL row
            self.urow = tk.Frame(self.drawer)
            self.urow.pack(fill="x", pady=(0, 7))
            self.url_wrap = tk.Frame(self.urow, padx=1, pady=1)
            self.url_wrap.pack(side="left", fill="x", expand=True, padx=(0, 6))
            self.url_var = tk.StringVar(value=self.ctrl.endpoint_url)
            self.ent_url = tk.Entry(self.url_wrap, textvariable=self.url_var, relief="flat", bd=0, font=(mono_font, 9))
            self.ent_url.pack(fill="x", ipady=4, ipadx=6)
            self.ent_url.bind("<Return>", lambda _e: self._on_apply_url())
            self.ent_url.bind("<Button-1>", self._focus_entry)
            self.ent_url.bind("<FocusIn>", lambda _e: self.url_wrap.configure(bg=self._pal["accent"]))
            self.ent_url.bind("<FocusOut>", lambda _e: self.url_wrap.configure(bg=self._pal["border"]))
            self._add_tooltip(self.ent_url, "LLM server URL (Ollama :11434, llama-server :8080, LM Studio :1234)")

            self.btn_url_wrap, self.btn_url_apply = self._make_bordered_btn(
                self.urow, "↻", self._on_apply_url, (ui_font, 9), padx=8, pady=2
            )
            self.btn_url_wrap.pack(side="right", fill="y")
            self._add_tooltip(self.btn_url_apply, "Apply URL and refresh models")
            self._attach_hover(
                self.btn_url_apply,
                lambda: self._pal["control"],
                lambda: self._pal["hover"],
                lambda: self._pal["text_sec"],
                lambda: self._pal["text_pri"],
                self.btn_url_wrap,
                lambda: self._pal["border"],
                lambda: self._pal["border_strong"],
            )

            # Multi-GPU selector (only when >1 GPU detected)
            self.cmb_gpu: ttk.Combobox | None = None
            if len(self.ctrl.gpus) > 1:
                gpu_labels: list[str] = []
                active_label = ""
                for i, g in enumerate(self.ctrl.gpus):
                    lbl = f"GPU {i} · {short_gpu_name(g.name)} ({g.vram_total / GIB:.0f}G)"
                    gpu_labels.append(lbl)
                    self._gpu_label_to_id[lbl] = g.id
                    if self.ctrl.gpu and g.id == self.ctrl.gpu.id:
                        active_label = lbl
                self.gpu_var = tk.StringVar(value=active_label or gpu_labels[0])
                self.cmb_gpu = ttk.Combobox(
                    self.drawer,
                    textvariable=self.gpu_var,
                    values=gpu_labels,
                    state="readonly",
                    font=(ui_font, 9),
                )
                self.cmb_gpu.pack(fill="x", pady=(0, 7))
                self.cmb_gpu.bind("<<ComboboxSelected>>", self._on_gpu_changed)

            # Row 1: Model + GGUF + Preset
            self.r1 = tk.Frame(self.drawer)
            self.r1.pack(fill="x", pady=(0, 7))
            self.model_var = tk.StringVar(value="qwen3:14b")
            self.cmb_model = ttk.Combobox(self.r1, textvariable=self.model_var, state="readonly", width=16, font=(mono_font, 9))
            self.cmb_model.pack(side="left", fill="x", expand=True, padx=(0, 5))
            self.cmb_model.bind("<<ComboboxSelected>>", self._on_model_changed)

            self.btn_gguf_wrap, self.btn_gguf = self._make_bordered_btn(
                self.r1, "GGUF", self._on_pick_gguf, (mono_font, 8), padx=7, pady=2
            )
            self.btn_gguf_wrap.pack(side="left", padx=(0, 5), fill="y")
            self._add_tooltip(self.btn_gguf, "Pick a local .gguf file to profile via llama-server")
            self._attach_hover(
                self.btn_gguf,
                lambda: self._pal["control"],
                lambda: self._pal["hover"],
                lambda: self._pal["text_sec"],
                lambda: self._pal["text_pri"],
                self.btn_gguf_wrap,
                lambda: self._pal["border"],
                lambda: self._pal["border_strong"],
            )

            self.preset_var = tk.StringVar(value="4K–32K")
            self.cmb_preset = ttk.Combobox(
                self.r1,
                textvariable=self.preset_var,
                values=("4K–32K", "2K–16K", "32K–64K", "Find Max"),
                state="readonly",
                width=9,
                font=(mono_font, 9),
            )
            self.cmb_preset.pack(side="right")

            # Row 2: Run CTA + Max Ctx + Stop + Report dropdown + MD
            self.r2 = tk.Frame(self.drawer)
            self.r2.pack(fill="x", pady=(0, 7))
            self.btn_start = tk.Button(
                self.r2,
                text="▶ Run",
                command=lambda: self._start_bench(None),
                relief="flat",
                bd=0,
                highlightthickness=0,
                padx=10,
                pady=3,
                cursor="hand2",
                font=(ui_font, 9, "bold"),
            )
            self.btn_start.pack(side="left", padx=(0, 5))
            self._attach_hover(
                self.btn_start,
                lambda: self._pal["cta_bg"],
                lambda: self._pal["cta_hover"],
                lambda: self._pal["cta_fg"],
                lambda: self._pal["cta_fg"],
            )

            self.btn_max_wrap, self.btn_max = self._make_bordered_btn(
                self.r2, "⚡ Max Ctx", lambda: self._start_bench("Find Max"), (ui_font, 8, "bold"), padx=7, pady=2
            )
            self.btn_max_wrap.pack(side="left", padx=(0, 5), fill="y")
            self._add_tooltip(self.btn_max, "1-click binary search for exact max safe context")
            self._attach_hover(
                self.btn_max,
                lambda: self._pal["control"],
                lambda: self._pal["accent_soft"],
                lambda: self._pal["accent"],
                lambda: self._pal["accent"],
                self.btn_max_wrap,
                lambda: self._pal["border"],
                lambda: self._pal["accent_bdr"],
            )

            self.btn_stop_wrap, self.btn_stop = self._make_bordered_btn(
                self.r2, "■ Stop", self.ctrl.stop_bench, (ui_font, 9, "bold"), padx=9, pady=2
            )
            self._attach_hover(
                self.btn_stop,
                lambda: self._pal["danger_bg"],
                lambda: self._pal["danger"],
                lambda: self._pal["danger"],
                lambda: "#ffffff",
                self.btn_stop_wrap,
                lambda: self._pal["danger"],
                lambda: self._pal["danger"],
            )

            self.report_var = tk.StringVar()
            self.cmb_report = ttk.Combobox(self.r2, textvariable=self.report_var, state="readonly", width=11, font=(mono_font, 8))
            self.cmb_report.pack(side="left", fill="x", expand=True, padx=(0, 5))
            self.cmb_report.bind("<<ComboboxSelected>>", self._on_report_selected)

            self.btn_md_wrap, self.btn_md = self._make_bordered_btn(
                self.r2, "MD", self._on_copy_md, (mono_font, 8, "bold"), padx=7, pady=2
            )
            self.btn_md_wrap.pack(side="right", fill="y")
            self._add_tooltip(self.btn_md, "Copy active report as Reddit/GitHub Markdown")
            self._attach_hover(
                self.btn_md,
                lambda: self._pal["control"],
                lambda: self._pal["hover"],
                lambda: self._pal["text_sec"],
                lambda: self._pal["text_pri"],
                self.btn_md_wrap,
                lambda: self._pal["border"],
                lambda: self._pal["border_strong"],
            )

            # Command Copy strip
            self.cmd_wrap = tk.Frame(self.drawer, padx=1, pady=1)
            self.cmd_row = tk.Frame(self.cmd_wrap, padx=8, pady=4)
            self.cmd_row.pack(fill="x")
            self.lbl_cmd = tk.Label(self.cmd_row, text="", anchor="w", font=(mono_font, 8))
            self.lbl_cmd.pack(side="left", fill="x", expand=True, padx=(0, 6))
            self._add_tooltip(self.lbl_cmd, lambda: self.active_cmd or "")
            self.btn_copy_wrap, self.btn_copy_cmd = self._make_bordered_btn(
                self.cmd_row, "Copy", self._on_copy_cmd, (mono_font, 8, "bold"), padx=7, pady=1
            )
            self.btn_copy_wrap.pack(side="right")
            self._add_tooltip(self.btn_copy_cmd, "Copy optimal launch command to clipboard")
            self._attach_hover(
                self.btn_copy_cmd,
                lambda: self._pal["control"],
                lambda: self._pal["hover"],
                lambda: self._pal["text_sec"],
                lambda: self._pal["text_pri"],
                self.btn_copy_wrap,
                lambda: self._pal["border"],
                lambda: self._pal["border_strong"],
            )

            # Color-coded Precision Results Table (read-only selectable tk.Text)
            self.txt_table = tk.Text(
                self.drawer,
                height=2,
                width=38,
                relief="flat",
                bd=0,
                highlightthickness=0,
                wrap="none",
                cursor="arrow",
                padx=2,
                pady=3,
                font=(mono_font, 8),
                state="disabled",
            )
            self.txt_table.pack(fill="x", pady=(0, 7))
            self._set_table_plain("No measurements yet.")

            # Top VRAM Processes bordered well
            self.pbox_wrap = tk.Frame(self.drawer, padx=1, pady=1)
            self.pbox_wrap.pack(fill="x", pady=(0, 8))
            self.pbox = tk.Frame(self.pbox_wrap, padx=9, pady=6)
            self.pbox.pack(fill="x")
            self.pbox_hdr = tk.Frame(self.pbox)
            self.pbox_hdr.pack(fill="x", pady=(0, 4))
            self.lbl_procs_hdr = tk.Label(self.pbox_hdr, text="TOP VRAM PROCESSES", anchor="w", font=(mono_font, 8, "bold"))
            self.lbl_procs_hdr.pack(side="left")
            self.btn_procs_refresh = tk.Button(
                self.pbox_hdr,
                text="↻",
                command=self.ctrl.refresh_processes_now_async,
                relief="flat",
                bd=0,
                highlightthickness=0,
                padx=4,
                pady=0,
                cursor="hand2",
                font=(ui_font, 9),
            )
            self.btn_procs_refresh.pack(side="right")
            self._add_tooltip(self.btn_procs_refresh, "Refresh GPU processes")
            self._attach_hover(
                self.btn_procs_refresh,
                lambda: self._pal["input"],
                lambda: self._pal["hover"],
                lambda: self._pal["text_mut"],
                lambda: self._pal["text_pri"],
            )

            self.txt_procs = tk.Text(
                self.pbox,
                height=1,
                width=36,
                relief="flat",
                bd=0,
                highlightthickness=0,
                wrap="none",
                cursor="arrow",
                padx=0,
                pady=0,
                font=(mono_font, 8),
                state="disabled",
            )
            self.txt_procs.pack(fill="x")
            self._render_procs_widget([])

            # Guardrails Footer (2 equal chip buttons)
            self.grow = tk.Frame(self.drawer)
            self.grow.pack(fill="x")
            self.btn_auto_wrap, self.btn_auto = self._make_bordered_btn(
                self.grow, "", self._on_cycle_auto_unload, (mono_font, 8), padx=6, pady=3
            )
            self.btn_auto_wrap.pack(side="left", fill="x", expand=True, padx=(0, 6))
            self._add_tooltip(
                self.btn_auto, "Auto-unload Ollama model when GPU stays <5% idle (cycles Off / 1m / 2m / 5m)"
            )
            self.btn_notify_wrap, self.btn_notify = self._make_bordered_btn(
                self.grow, "", self._on_toggle_notify, (mono_font, 8), padx=6, pady=3
            )
            self.btn_notify_wrap.pack(side="right", fill="x", expand=True)
            self._add_tooltip(self.btn_notify, "Visual & desktop alerts on VRAM >90%, GTT/Shared spillover, or high temp")
            self._sync_guardrail_buttons()

            # Bind full-surface dragging across all passive card & pill widgets
            for w in (
                self.outer,
                self.rim,
                self.pill_frame,
                self.pill_readout,
                self.lbl_pill_dot,
                self.lbl_pill_vram,
                self.lbl_pill_meta,
                self.body,
                self.sec_hdr,
                self.lbl_dot,
                self.lbl_brand,
                self.lbl_alert_chip,
                self.sec_hw,
                self.hw_left,
                self.lbl_gpu_name,
                self.lbl_gpu_dot,
                self.lbl_gpu_cap,
                self.lbl_sensors,
                self.sec_vram,
                self.vrow,
                self.vram_left,
                self.lbl_vram_used,
                self.lbl_vram_tot,
                self.lbl_vram_pct,
                self.lbl_vram_bar_img,
                self.split_row,
                self.lbl_dot_llm,
                self.lbl_txt_llm,
                self.lbl_val_llm,
                self.lbl_dot_oth,
                self.lbl_txt_oth,
                self.lbl_val_oth,
                self.lbl_val_free,
                self.lbl_spark_img,
                self.mem_row,
                self.gtt_box,
                self.lbl_gtt_key,
                self.lbl_gtt_val,
                self.lbl_mem_dot,
                self.ram_box,
                self.lbl_ram_key,
                self.lbl_ram_val,
                self.sec_ol,
                self.ol_left,
                self.lbl_ol_dot,
                self.lbl_ol_name,
                self.lbl_ol_meta,
                self.lbl_ol_idle,
                self.sec_tel,
                self.srow,
                self.sweet_wrap,
                self.sweet_pill,
                self.lbl_sweet_star,
                self.lbl_sweet_title,
                self.lbl_sweet_ctx,
                self.lbl_sweet_gen,
                self.lbl_step,
            ):
                self._bind_drag(w)
            for cell_f, key_l, val_row, num_l, unit_l in self.stat_cells:
                for w in (cell_f, key_l, val_row, num_l, unit_l):
                    self._bind_drag(w)

        def _add_vdiv(self, parent: tk.Frame) -> None:
            d = tk.Frame(parent, width=1)
            d.pack(side="left", fill="y", pady=2)
            self.stat_vdivs.append(d)

        def _make_stat_cell(self, parent: tk.Frame, title: str, pad_left: int) -> tuple[tk.Label, tk.Label]:
            cell = tk.Frame(parent, padx=0, pady=1)
            cell.pack(side="left", fill="x", expand=True, padx=(pad_left, 6))
            k = tk.Label(cell, text=title, anchor="w", font=(mono_font, 8, "bold"))
            k.pack(fill="x")
            val_row = tk.Frame(cell)
            val_row.pack(fill="x", pady=(2, 0))
            num = tk.Label(val_row, text="-", anchor="w", font=(mono_font, 11, "bold"))
            num.pack(side="left", anchor="s")
            unit = tk.Label(val_row, text="", anchor="w", font=(mono_font, 8))
            unit.pack(side="left", anchor="s", padx=(3, 0), pady=(0, 1))
            self.stat_cells.append((cell, k, val_row, num, unit))
            return num, unit

        def _set_stat_pair(self, pair: tuple[tk.Label, tk.Label], raw_str: str) -> None:
            num_lbl, unit_lbl = pair
            p = self._pal
            if not raw_str or raw_str == "-":
                num_lbl.configure(text="-", fg=p["text_mut"])
                unit_lbl.configure(text="", fg=p["text_sec"])
                return
            parts = raw_str.split(" ", 1)
            num_lbl.configure(text=parts[0], fg=p["text_pri"])
            unit_lbl.configure(text=parts[1] if len(parts) > 1 else "", fg=p["text_sec"])

        def _update_gpu_header(self) -> None:
            g = self.ctrl.gpu
            if g:
                self.lbl_gpu_name.configure(text=short_gpu_name(g.name))
                self.lbl_gpu_dot.configure(text=" · ")
                self.lbl_gpu_cap.configure(text=f"{g.vram_total / GIB:.0f}G")
            else:
                self.lbl_gpu_name.configure(text="No GPU sensor")
                self.lbl_gpu_dot.configure(text="")
                self.lbl_gpu_cap.configure(text="")

        def _render_ppm_image(self, rgba: bytes, w: int, h: int) -> tk.PhotoImage | None:
            try:
                ppm = rgba_to_ppm(rgba, w, h)
                return tk.PhotoImage(master=self.root, format="ppm", data=ppm)
            except tk.TclError as exc:
                logger.debug("PPM PhotoImage render failed: %s", exc)
                return None

        def _update_graphics_images(self, pct: float, llm_pct: float, alert_level: str) -> None:
            bar_rgba = render_vram_bar_rgba(self._bar_w, self._bar_h, pct, llm_pct=llm_pct, theme=self.theme)
            bar_img = self._render_ppm_image(bar_rgba, self._bar_w, self._bar_h)
            if bar_img is not None:
                self._img_vram_bar = bar_img
                self.lbl_vram_bar_img.configure(image=bar_img)

            pts = list(self.spark_pts) if self.spark_pts else [0.0, 0.0]
            spark_rgba = render_sparkline_rgba(self._spark_w, self._spark_h, pts, alert_level=alert_level, theme=self.theme)
            spark_img = self._render_ppm_image(spark_rgba, self._spark_w, self._spark_h)
            if spark_img is not None:
                self._img_spark = spark_img
                self.lbl_spark_img.configure(image=spark_img)

        def _apply_theme(self) -> None:
            p = self._pal
            self.root.configure(bg=p["border_strong"])
            self.outer.configure(bg=p["border_strong"])
            if self._last_alert_level == "ok":
                self.rim.configure(bg=p["panel"], padx=0, pady=0)

            # Style ttk.Combobox + its Tk dropdown Listbox (critical on Windows Dark mode)
            self.style.configure(
                "TCombobox",
                fieldbackground=p["input"],
                background=p["control"],
                foreground=p["text_pri"],
                arrowcolor=p["text_sec"],
                bordercolor=p["border"],
                lightcolor=p["border"],
                darkcolor=p["border"],
                padding=3,
            )
            self.style.map(
                "TCombobox",
                fieldbackground=[("readonly", p["input"])],
                foreground=[("readonly", p["text_pri"])],
                selectbackground=[("readonly", p["input"])],
                selectforeground=[("readonly", p["text_pri"])],
                bordercolor=[("focus", p["accent"]), ("hover", p["border_strong"])],
            )
            self.root.option_add("*TCombobox*Listbox.background", p["input"])
            self.root.option_add("*TCombobox*Listbox.foreground", p["text_pri"])
            self.root.option_add("*TCombobox*Listbox.selectBackground", p["sel_bg"])
            self.root.option_add("*TCombobox*Listbox.selectForeground", p["text_pri"])

            # Pill
            self.pill_frame.configure(bg=p["panel"])
            self.pill_readout.configure(bg=p["panel"])
            self.lbl_pill_dot.configure(bg=p["panel"])
            self.lbl_pill_vram.configure(bg=p["panel"], fg=p["text_pri"])
            self.lbl_pill_meta.configure(bg=p["panel"], fg=p["text_sec"])
            self.btn_pill_expand.configure(bg=p["panel"], fg=p["text_mut"], activebackground=p["hover"], activeforeground=p["text_pri"])
            self.btn_pill_eject.configure(
                bg=p["panel"], fg=p["text_sec"], disabledforeground=p["text_mut"], activebackground=p["hover"], activeforeground=p["text_pri"]
            )

            # Card bands & dividers
            self.body.configure(bg=p["panel"])
            for d in self.dividers:
                d.configure(bg=p["border"])

            # Header
            self.sec_hdr.configure(bg=p["panel"])
            self.lbl_dot.configure(bg=p["panel"])
            self.lbl_brand.configure(bg=p["panel"], fg=p["text_pri"])
            for key, b in self.header_buttons:
                fg = p["accent"] if (key == "pin" and self.pinned) else p["text_mut"]
                abg = p["danger_bg"] if key == "close" else p["hover"]
                afg = p["danger"] if key == "close" else p["text_pri"]
                b.configure(bg=p["panel"], fg=fg, activebackground=abg, activeforeground=afg)

            # Hardware row
            self.sec_hw.configure(bg=p["panel"])
            self.hw_left.configure(bg=p["panel"])
            self.lbl_gpu_name.configure(bg=p["panel"], fg=p["text_pri"])
            self.lbl_gpu_dot.configure(bg=p["panel"], fg=p["text_mut"])
            self.lbl_gpu_cap.configure(bg=p["panel"], fg=p["text_sec"])
            self.lbl_sensors.configure(bg=p["panel"], fg=p["text_sec"])

            # Hero VRAM block
            self.sec_vram.configure(bg=p["panel"])
            self.vrow.configure(bg=p["panel"])
            self.vram_left.configure(bg=p["panel"])
            self.lbl_vram_used.configure(bg=p["panel"], fg=p["text_pri"])
            self.lbl_vram_tot.configure(bg=p["panel"], fg=p["text_sec"])
            self.lbl_vram_pct.configure(bg=p["panel"], fg=p["text_pri"])
            self.lbl_vram_bar_img.configure(bg=p["panel"])
            self.split_row.configure(bg=p["panel"])
            self.lbl_dot_llm.configure(bg=p["panel"], fg=p["llm_dot"])
            self.lbl_txt_llm.configure(bg=p["panel"], fg=p["text_sec"])
            self.lbl_val_llm.configure(bg=p["panel"], fg=p["text_pri"])
            self.lbl_dot_oth.configure(bg=p["panel"], fg=p["other_dot"])
            self.lbl_txt_oth.configure(bg=p["panel"], fg=p["text_sec"])
            self.lbl_val_oth.configure(bg=p["panel"], fg=p["text_pri"])
            self.lbl_val_free.configure(bg=p["panel"], fg=p["text_mut"])
            self.lbl_spark_img.configure(bg=p["panel"])

            self.mem_row.configure(bg=p["panel"])
            self.gtt_box.configure(bg=p["panel"])
            self.lbl_gtt_key.configure(bg=p["panel"], fg=p["text_sec"])
            self.lbl_gtt_val.configure(bg=p["panel"], fg=p["text_pri"])
            self.lbl_mem_dot.configure(bg=p["panel"], fg=p["text_mut"])
            self.ram_box.configure(bg=p["panel"])
            self.lbl_ram_key.configure(bg=p["panel"], fg=p["text_sec"])
            self.lbl_ram_val.configure(bg=p["panel"], fg=p["text_pri"])

            # Ollama strip
            self.sec_ol.configure(bg=p["ol_bg"])
            self.ol_left.configure(bg=p["ol_bg"])
            self.lbl_ol_dot.configure(bg=p["ol_bg"])
            self.lbl_ol_name.configure(bg=p["ol_bg"], fg=p["text_mut"])
            self.lbl_ol_meta.configure(bg=p["ol_bg"], fg=p["text_sec"])
            self.lbl_ol_idle.configure(bg=p["ol_bg"], fg=p["accent"])
            self.btn_eject.configure(
                bg=p["ol_bg"], fg=p["text_sec"], disabledforeground=p["text_mut"], activebackground=p["hover"], activeforeground=p["text_pri"]
            )

            # Telemetry strip + Sweet Spot pill
            self.sec_tel.configure(bg=p["panel"])
            self.srow.configure(bg=p["panel"])
            for d in self.stat_vdivs:
                d.configure(bg=p["border"])
            for cell_f, key_l, val_row, num_l, unit_l in self.stat_cells:
                cell_f.configure(bg=p["panel"])
                key_l.configure(bg=p["panel"], fg=p["text_sec"])
                val_row.configure(bg=p["panel"])
                num_l.configure(bg=p["panel"], fg=p["text_mut"] if num_l["text"] == "-" else p["text_pri"])
                unit_l.configure(bg=p["panel"], fg=p["text_sec"])

            self.sweet_wrap.configure(bg=p["border_subtle"])
            self.sweet_pill.configure(bg=p["control"])
            self.lbl_sweet_star.configure(bg=p["control"], fg=p["text_pri"])
            self.lbl_sweet_title.configure(bg=p["control"], fg=p["text_pri"] if self.active_report else p["text_mut"])
            self.lbl_sweet_ctx.configure(bg=p["control"], fg=p["text_sec"])
            self.lbl_sweet_gen.configure(bg=p["control"], fg=p["text_pri"])
            self.lbl_step.configure(bg=p["control"], fg=p["text_mut"])

            # Recessed Drawer
            self.drawer.configure(bg=p["canvas"])
            self.urow.configure(bg=p["canvas"])
            self.url_wrap.configure(bg=p["border"])
            self.ent_url.configure(bg=p["input"], fg=p["text_pri"], insertbackground=p["accent"], selectbackground=p["sel_bg"])
            self.btn_url_wrap.configure(bg=p["border"])
            self.btn_url_apply.configure(bg=p["control"], fg=p["text_sec"], activebackground=p["hover"], activeforeground=p["text_pri"])

            self.r1.configure(bg=p["canvas"])
            self.btn_gguf_wrap.configure(bg=p["border"])
            self.btn_gguf.configure(bg=p["control"], fg=p["text_sec"], activebackground=p["hover"], activeforeground=p["text_pri"])

            self.r2.configure(bg=p["canvas"])
            self.btn_start.configure(bg=p["cta_bg"], fg=p["cta_fg"], activebackground=p["cta_hover"], activeforeground=p["cta_fg"])
            self.btn_max_wrap.configure(bg=p["border"])
            self.btn_max.configure(bg=p["control"], fg=p["accent"], activebackground=p["accent_soft"], activeforeground=p["accent"])
            self.btn_stop_wrap.configure(bg=p["danger"])
            self.btn_stop.configure(bg=p["danger_bg"], fg=p["danger"], activebackground=p["danger"], activeforeground="#ffffff")
            self.btn_md_wrap.configure(bg=p["border"])
            self.btn_md.configure(bg=p["control"], fg=p["text_sec"], activebackground=p["hover"], activeforeground=p["text_pri"])

            self.cmd_wrap.configure(bg=p["border"])
            self.cmd_row.configure(bg=p["input"])
            self.lbl_cmd.configure(bg=p["input"], fg=p["text_sec"])
            self.btn_copy_wrap.configure(bg=p["border"])
            self.btn_copy_cmd.configure(bg=p["control"], fg=p["text_sec"], activebackground=p["hover"], activeforeground=p["text_pri"])

            self.txt_table.configure(bg=p["canvas"], fg=p["text_pri"], selectbackground=p["sel_bg"])
            self._configure_table_tags()

            self.pbox_wrap.configure(bg=p["border"])
            self.pbox.configure(bg=p["input"])
            self.pbox_hdr.configure(bg=p["input"])
            self.lbl_procs_hdr.configure(bg=p["input"], fg=p["text_mut"])
            self.btn_procs_refresh.configure(bg=p["input"], fg=p["text_mut"], activebackground=p["hover"], activeforeground=p["text_pri"])
            self.txt_procs.configure(bg=p["input"], fg=p["text_pri"], selectbackground=p["sel_bg"])
            self._configure_procs_tags()

            self.grow.configure(bg=p["canvas"])
            self._sync_guardrail_buttons()

            if self.active_report is not None:
                self._render_active_report_widgets()
            self._update_graphics_images(self.spark_pts[-1] if self.spark_pts else 0.0, 0.0, self._last_alert_level)

        def _configure_table_tags(self) -> None:
            p = self._pal
            self.txt_table.tag_configure("hdr", foreground=p["text_sec"])
            self.txt_table.tag_configure("ctx", foreground=p["text_sec"])
            self.txt_table.tag_configure("pri", foreground=p["text_pri"])
            self.txt_table.tag_configure("pri_b", foreground=p["text_pri"], font=(mono_font, 8, "bold"))
            self.txt_table.tag_configure("sec", foreground=p["text_sec"])
            self.txt_table.tag_configure("blue_b", foreground=p["accent"], font=(mono_font, 8, "bold"))
            self.txt_table.tag_configure("ok_b", foreground=p["ok"], font=(mono_font, 8, "bold"))
            self.txt_table.tag_configure("warn_b", foreground=p["warn"], font=(mono_font, 8, "bold"))
            self.txt_table.tag_configure("bad", foreground=p["danger"])
            self.txt_table.tag_configure("bad_b", foreground=p["danger"], font=(mono_font, 8, "bold"))
            self.txt_table.tag_configure("skip", foreground=p["text_mut"])
            self.txt_table.tag_configure("sweet_bg", background=p["row_hl"])

        def _configure_procs_tags(self) -> None:
            p = self._pal
            self.txt_procs.tag_configure("muted", foreground=p["text_mut"])
            self.txt_procs.tag_configure("name", foreground=p["text_pri"])
            self.txt_procs.tag_configure("mem_blue", foreground=p["accent"], font=(mono_font, 8, "bold"))
            self.txt_procs.tag_configure("mem_red", foreground=p["danger"], font=(mono_font, 8, "bold"))
            self.txt_procs.tag_configure("mem_sec", foreground=p["text_sec"], font=(mono_font, 8, "bold"))

        def _set_table_plain(self, text: str, tag: str = "sec") -> None:
            lines = text.splitlines() or [""]
            self.txt_table.configure(state="normal", height=min(8, max(1, len(lines))))
            self.txt_table.delete("1.0", "end")
            self.txt_table.insert("end", text, tag)
            self.txt_table.configure(state="disabled")

        def _render_results_table(self, results: list[dict[str, Any]], sweet_spot: dict[str, Any] | None) -> None:
            if not results:
                self._set_table_plain("No measurements yet.")
                return
            self.txt_table.configure(state="normal", height=min(10, max(2, len(results) + 1)))
            self.txt_table.delete("1.0", "end")
            self.txt_table.insert("end", "CTX     PEAK  PREFILL   GEN  STATUS", "hdr")
            for r in results:
                self.txt_table.insert("end", "\n")
                c = f"{int(r['context']):<6d}"
                pk_gb = (r["peak_vram_bytes"] / GIB) if r.get("peak_vram_bytes") else None
                pk = f"{pk_gb:.1f}G".rjust(5) if pk_gb is not None else "    -"
                pf = f"{r['prefill_tps']:.0f}".rjust(7) if r.get("prefill_tps") else "      -"
                gn = f"{r['gen_tps']:.1f}".rjust(5) if r.get("gen_tps") else "    -"
                st = str(r.get("status") or "-")
                is_sweet = bool(sweet_spot and r.get("context") == sweet_spot.get("context") and st == "OK")

                if is_sweet:
                    self.txt_table.insert("end", f"{c} ", ("pri_b", "sweet_bg"))
                    self.txt_table.insert("end", f"{pk}  ", ("pri_b", "sweet_bg"))
                    self.txt_table.insert("end", f"{pf} ", ("pri", "sweet_bg"))
                    self.txt_table.insert("end", f"{gn}  ", ("blue_b", "sweet_bg"))
                    self.txt_table.insert("end", "OK ★  ", ("ok_b", "sweet_bg"))
                elif st == "OK":
                    self.txt_table.insert("end", f"{c} ", "ctx")
                    self.txt_table.insert("end", f"{pk}  ", "pri")
                    self.txt_table.insert("end", f"{pf} ", "sec")
                    self.txt_table.insert("end", f"{gn}  ", "pri")
                    self.txt_table.insert("end", "OK", "ok_b")
                elif st in ("SPILL", "CPU_SPLIT", "CAPPED", "TRUNCATED"):
                    self.txt_table.insert("end", f"{c} ", "ctx")
                    self.txt_table.insert("end", f"{pk}  ", "pri")
                    self.txt_table.insert("end", f"{pf} {gn}  ", "sec")
                    self.txt_table.insert("end", st, "warn_b")
                elif st == "SKIPPED":
                    self.txt_table.insert("end", f"{c} {pk}  {pf} {gn}  SKIPPED", "skip")
                else:
                    self.txt_table.insert("end", f"{c} ", "ctx")
                    self.txt_table.insert("end", f"{pk}  ", "bad")
                    self.txt_table.insert("end", f"{pf} {gn}  ", "sec")
                    self.txt_table.insert("end", st, "bad_b")
            self.txt_table.configure(state="disabled")

        def _render_procs_widget(self, procs: list[VramProcess]) -> None:
            self.txt_procs.configure(state="normal", height=max(1, min(6, len(procs))))
            self.txt_procs.delete("1.0", "end")
            if not procs:
                self.txt_procs.insert("end", "No active GPU processes detected.", "muted")
                self.txt_procs.configure(state="disabled")
                return
            for i, proc in enumerate(procs):
                if i > 0:
                    self.txt_procs.insert("end", "\n")
                name_col = f"{proc.name[:19]:<19s} "
                pid_col = f"#{proc.pid:<6d} " if proc.pid > 0 else "ollama  "
                mem_col = _fmt_proc_mem(proc.vram_bytes).rjust(6)
                mem_tag = "mem_red" if proc.vram_bytes >= 12 * GIB else ("mem_blue" if proc.vram_bytes >= 1 * GIB else "mem_sec")
                self.txt_procs.insert("end", name_col, "name")
                self.txt_procs.insert("end", pid_col, "muted")
                self.txt_procs.insert("end", mem_col, mem_tag)
            self.txt_procs.configure(state="disabled")

        def _focus_entry(self, _ev: Any) -> None:
            try:
                self.root.focus_force()
                self.ent_url.focus_set()
            except tk.TclError:
                pass

        def _sync_guardrail_buttons(self) -> None:
            p = self._pal
            if self.auto_unload_sec > 0:
                self.btn_auto_wrap.configure(bg=p["accent_bdr"])
                self.btn_auto.configure(
                    text=f"Auto-Unload: {self.auto_unload_sec // 60}m",
                    bg=p["accent_soft"],
                    fg=p["accent"],
                    activebackground=p["accent_soft"],
                    activeforeground=p["accent"],
                    font=(mono_font, 8, "bold"),
                )
            else:
                self.btn_auto_wrap.configure(bg=p["border"])
                self.btn_auto.configure(
                    text="Auto-Unload: Off",
                    bg=p["control"],
                    fg=p["text_sec"],
                    activebackground=p["hover"],
                    activeforeground=p["text_pri"],
                    font=(mono_font, 8),
                )

            if self.notify_enabled:
                self.btn_notify_wrap.configure(bg=p["accent_bdr"])
                self.btn_notify.configure(
                    text="Spill Alerts: On",
                    bg=p["accent_soft"],
                    fg=p["accent"],
                    activebackground=p["accent_soft"],
                    activeforeground=p["accent"],
                    font=(mono_font, 8, "bold"),
                )
            else:
                self.btn_notify_wrap.configure(bg=p["border"])
                self.btn_notify.configure(
                    text="Spill Alerts: Off",
                    bg=p["control"],
                    fg=p["text_sec"],
                    activebackground=p["hover"],
                    activeforeground=p["text_pri"],
                    font=(mono_font, 8),
                )

        def _toggle_theme(self) -> None:
            self.theme = "light" if self.theme == "dark" else "dark"
            self._apply_theme()
            self._persist()

        def _on_cycle_auto_unload(self) -> None:
            idx = AUTO_UNLOAD_STEPS.index(self.auto_unload_sec) if self.auto_unload_sec in AUTO_UNLOAD_STEPS else 0
            self.auto_unload_sec = AUTO_UNLOAD_STEPS[(idx + 1) % len(AUTO_UNLOAD_STEPS)]
            self.ctrl.set_auto_unload(enabled=self.auto_unload_sec > 0, timeout_sec=self.auto_unload_sec or 120)
            self._sync_guardrail_buttons()
            self._persist()

        def _on_toggle_notify(self) -> None:
            self.notify_enabled = not self.notify_enabled
            self.ctrl.set_notify_enabled(self.notify_enabled)
            self._sync_guardrail_buttons()
            self._persist()

        def _refit_window(self, preserve_pos: bool = True) -> None:
            cur_x = self.root.winfo_x()
            cur_y = self.root.winfo_y()
            self.root.geometry("")
            self.root.update_idletasks()
            if preserve_pos:
                cx, cy = clamp_position(
                    cur_x,
                    cur_y,
                    max(self.root.winfo_reqwidth(), 220),
                    max(self.root.winfo_reqheight(), 36),
                    0,
                    0,
                    self.root.winfo_screenwidth(),
                    self.root.winfo_screenheight(),
                )
                self.root.geometry(f"+{cx}+{cy}")

        def _sync_mode_visibility(self, preserve_pos: bool = True) -> None:
            if self.pill_mode:
                self.body.pack_forget()
                self.pill_frame.pack(fill="both", expand=True)
                self.ctrl.set_processes_polling(False)
            else:
                self.pill_frame.pack_forget()
                self.body.pack(fill="both", expand=True)
                if self.expanded:
                    self.drawer_div.pack(fill="x")
                    self.drawer.pack(fill="x")
                    self.btn_expand.configure(text="▴")
                    self.ctrl.set_processes_polling(True)
                else:
                    self.drawer.pack_forget()
                    self.drawer_div.pack_forget()
                    self.btn_expand.configure(text="▾")
                    self.ctrl.set_processes_polling(False)
            self._refit_window(preserve_pos=preserve_pos)

        def _toggle_pill(self) -> None:
            self.pill_mode = not self.pill_mode
            self._sync_mode_visibility(preserve_pos=True)
            self._persist()

        def _start_drag(self, ev: Any) -> None:
            self._drag_off_x = ev.x_root - self.root.winfo_x()
            self._drag_off_y = ev.y_root - self.root.winfo_y()

        def _do_drag(self, ev: Any) -> None:
            x = ev.x_root - self._drag_off_x
            y = ev.y_root - self._drag_off_y
            self.root.geometry(f"+{x}+{y}")

        def _snap_corner(self, side: str) -> None:
            self.root.update_idletasks()
            sw = self.root.winfo_screenwidth()
            w = max(self.root.winfo_width(), self.root.winfo_reqwidth(), 356)
            x = 14 if side == "left" else max(14, sw - w - 14)
            self.root.geometry(f"+{x}+20")
            self._persist()

        def _toggle_pin(self) -> None:
            self.pinned = not self.pinned
            self.root.attributes("-topmost", self.pinned)
            p = self._pal
            self.btn_pin.configure(fg=p["accent"] if self.pinned else p["text_mut"])
            self._persist()

        def _toggle_drawer(self) -> None:
            self.expanded = not self.expanded
            if self.expanded:
                self.ctrl.refresh_processes_now_async()
            self._sync_mode_visibility(preserve_pos=True)
            self._persist()

        def _persist(self) -> None:
            if not self._alive:
                return
            try:
                x, y = self.root.winfo_x(), self.root.winfo_y()
            except tk.TclError:
                return
            save_hud_config(
                {
                    "x": x,
                    "y": y,
                    "pinned": self.pinned,
                    "expanded": self.expanded,
                    "pill_mode": self.pill_mode,
                    "theme": self.theme,
                    "auto_unload_sec": self.auto_unload_sec,
                    "notify_enabled": self.notify_enabled,
                    "endpoint_url": self.ctrl.endpoint_url,
                }
            )

        def _on_apply_url(self) -> None:
            clean = self.ctrl.set_endpoint_url(self.url_var.get())
            self.url_var.set(clean)
            self._persist()
            self._trigger_model_refresh()

        def _on_gpu_changed(self, _ev: Any) -> None:
            gid = self._gpu_label_to_id.get(self.gpu_var.get(), self.gpu_var.get())
            self.ctrl.set_gpu_by_id(gid)
            self._update_gpu_header()
            self.ctrl.refresh_processes_now_async()

        def _on_model_changed(self, _ev: Any) -> None:
            if not (self.model_var.get() or "").startswith("[GGUF] "):
                self.selected_gguf = None

        def _on_pick_gguf(self) -> None:
            path = filedialog.askopenfilename(
                title="Select GGUF model", filetypes=[("GGUF models", "*.gguf"), ("All files", "*.*")]
            )
            if path:
                self.selected_gguf = path
                tag = f"[GGUF] {Path(path).name}"
                vals = list(self.cmb_model["values"])
                self.cmb_model["values"] = [tag] + [v for v in vals if v != tag]
                self.model_var.set(tag)

        def _trigger_model_refresh(self) -> None:
            self.ctrl.refresh_models_async(
                lambda m: self._schedule_ui(lambda models=m: self._set_models(models or ["qwen3:14b"]))
            )

        def _set_models(self, models: list[str]) -> None:
            if not self._alive:
                return
            self.cmb_model["values"] = models
            pick = next((m for m in models if "qwen3:14b" in m), models[0])
            self.model_var.set(pick)
            self.selected_gguf = None

        def _on_eject(self) -> None:
            if self.ctrl.unload_models_async(
                lambda m: self._schedule_ui(lambda models=m: self._render_loaded(models, None))
            ):
                p = self._pal
                self.btn_eject.configure(state="disabled")
                self.btn_pill_eject.configure(state="disabled")
                self.lbl_ol_dot.configure(text="")
                self.lbl_ol_name.configure(text="Unloading VRAM...", fg=p["warn"], font=(mono_font, 9))
                self.lbl_ol_meta.configure(text="")
                self.lbl_ol_idle.configure(text="")

        def _render_loaded(self, models: list[dict[str, Any]], idle_rem: int | None) -> None:
            if not self._alive:
                return
            p = self._pal
            if not models:
                self.lbl_ol_dot.configure(text="")
                self.lbl_ol_name.configure(text="VRAM idle · no loaded Ollama model", fg=p["text_mut"], font=(mono_font, 9))
                self.lbl_ol_meta.configure(text="")
                self.lbl_ol_idle.configure(text="")
                self.btn_eject.configure(state="disabled")
                self.btn_pill_eject.configure(state="disabled")
                return
            m = models[0]
            extra = f" +{len(models) - 1}" if len(models) > 1 else ""
            gb = m["size_vram_bytes"] / GIB
            pct = m["gpu_pct"]
            if pct < 98.0:
                self.lbl_ol_dot.configure(text="⚠ ", fg=p["warn"])
                self.lbl_ol_name.configure(text=f"{m['name']}{extra}", fg=p["text_pri"], font=(mono_font, 9, "bold"))
                self.lbl_ol_meta.configure(text=f" · {pct:.0f}% GPU · {gb:.1f}G", fg=p["warn"])
            else:
                self.lbl_ol_dot.configure(text="● ", fg=p["ok"])
                self.lbl_ol_name.configure(text=f"{m['name']}{extra}", fg=p["text_pri"], font=(mono_font, 9, "bold"))
                self.lbl_ol_meta.configure(text=f" · 100% GPU · {gb:.1f}G", fg=p["text_sec"])
            if idle_rem is not None:
                mm, ss = divmod(idle_rem, 60)
                self.lbl_ol_idle.configure(text=f" · {mm}:{ss:02d}", fg=p["accent"])
            else:
                self.lbl_ol_idle.configure(text="")
            self.btn_eject.configure(state="normal")
            self.btn_pill_eject.configure(state="normal")

        def _on_copy_md(self) -> None:
            if not self.active_report:
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(format_markdown_report(self.active_report))
            self.btn_md.configure(text="✓ MD")
            self.root.after(1500, lambda: self._alive and self.btn_md.configure(text="MD"))

        def _on_copy_cmd(self) -> None:
            if not self.active_cmd:
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(self.active_cmd)
            self.btn_copy_cmd.configure(text="✓ Copied")
            self.root.after(1500, lambda: self._alive and self.btn_copy_cmd.configure(text="Copy"))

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

        def _render_active_report_widgets(self) -> None:
            data = self.active_report
            if not data:
                return
            p = self._pal
            sw = data.get("sweet_spot")
            results = data.get("results") or []
            ok_rows = [r for r in results if r.get("status") == "OK"]
            ref = sw or (ok_rows[-1] if ok_rows else None)
            if ref:
                self._set_stat_pair(self.val_prefill, fmt_tps(ref.get("prefill_tps")))
                self._set_stat_pair(self.val_gen, fmt_tps(ref.get("gen_tps")))
                self._set_stat_pair(self.val_peak, fmt_gb(ref.get("peak_vram_bytes")))
            if sw:
                self.lbl_sweet_star.configure(fg=p["text_pri"])
                self.lbl_sweet_title.configure(text="Sweet Spot", fg=p["text_pri"], font=(mono_font, 8, "bold"))
                self.lbl_sweet_ctx.configure(text=f" · ctx={sw['context']} · ", fg=p["text_sec"])
                self.lbl_sweet_gen.configure(text=fmt_tps(sw.get("gen_tps")), fg=p["text_pri"])
            else:
                self.lbl_sweet_star.configure(fg=p["text_mut"])
                self.lbl_sweet_title.configure(text="No Sweet Spot", fg=p["text_mut"], font=(mono_font, 8))
                self.lbl_sweet_ctx.configure(text="")
                self.lbl_sweet_gen.configure(text="")
            self._render_results_table(results, sw)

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
                self.lbl_cmd.configure(text=self.active_cmd[:40] + ("…" if len(self.active_cmd) > 40 else ""))
                self.cmd_wrap.pack(fill="x", pady=(0, 7), before=self.txt_table)
            else:
                self.cmd_wrap.pack_forget()
            if self.expanded and not self.pill_mode:
                self._refit_window(preserve_pos=True)

        def _start_bench(self, forced_preset: str | None) -> None:
            model = self.model_var.get() or "qwen3:14b"
            preset = forced_preset or self.preset_var.get()
            gguf = self.selected_gguf if model.startswith("[GGUF] ") else None
            started = self.ctrl.start_bench(
                model=model,
                preset=preset,
                gguf_path=gguf,
                on_table=lambda txt: self._schedule_ui(lambda t=txt: self._set_table_plain(t, "bad")),
                on_rows=lambda rows: self._schedule_ui(lambda r=rows: self._render_results_table(r, None)),
                on_finish=lambda rc, out_p: self._schedule_ui(lambda r=rc, op=out_p: self._on_finished(r, op)),
            )
            if started:
                self.btn_start.pack_forget()
                self.btn_max_wrap.pack_forget()
                self.btn_stop_wrap.pack(side="left", padx=(0, 5), fill="y", before=self.cmb_report)
                self._set_table_plain(f"Running {model} ({preset})...", "blue_b")

        def _on_finished(self, _rc: int, out_path: Path) -> None:
            if not self._alive:
                return
            self.btn_stop_wrap.pack_forget()
            self.btn_start.pack(side="left", padx=(0, 5), before=self.cmb_report)
            self.btn_max_wrap.pack(side="left", padx=(0, 5), fill="y", before=self.cmb_report)
            if out_path.is_file():
                self._load_reports_and_latest(select_name=out_path.name)

        def _tick(self) -> None:
            if not self._alive:
                return
            p = self._pal
            st = self.ctrl.snapshot()
            gpu_snap, ram_snap = st.gpu_snap, st.ram_snap
            alert = st.alert
            self._last_alert_level = alert.level
            self._last_alert_detail = alert.detail

            # Alert border pulse & chip
            if alert.level == "crit":
                self._pulse_phase = not self._pulse_phase
                self.rim.configure(bg=p["danger_pulse"] if self._pulse_phase else p["danger"], padx=2, pady=2)
                self.alert_chip_wrap.configure(bg=p["danger"])
                self.lbl_alert_chip.configure(text=alert.badge, bg=p["danger_bg"], fg=p["danger"])
                self.alert_chip_wrap.pack(side="left", padx=(2, 0))
            elif alert.level == "warn":
                self._pulse_phase = not self._pulse_phase
                self.rim.configure(bg=p["warn_pulse"] if self._pulse_phase else p["warn"], padx=2, pady=2)
                self.alert_chip_wrap.configure(bg=p["warn"])
                self.lbl_alert_chip.configure(text=alert.badge, bg=p["warn_bg"], fg=p["warn"])
                self.alert_chip_wrap.pack(side="left", padx=(2, 0))
            else:
                self.rim.configure(bg=p["panel"], padx=0, pady=0)
                self.alert_chip_wrap.pack_forget()

            used_short = "-"
            temp_short = ""
            pwr_short = ""
            if gpu_snap is not None and gpu_snap.vram_total > 0:
                used_g = gpu_snap.vram_used / GIB
                tot_g = gpu_snap.vram_total / GIB
                pct = (gpu_snap.vram_used / gpu_snap.vram_total) * 100.0
                used_short = f"{used_g:.1f}/{tot_g:.1f} GB"
                pct_col = p["danger"] if (pct >= 92 or alert.level == "crit") else (p["warn"] if (pct >= 85 or alert.level == "warn") else p["text_pri"])
                self.lbl_vram_used.configure(text=f"{used_g:.2f}")
                self.lbl_vram_tot.configure(text=f"/ {tot_g:.2f} GB")
                self.lbl_vram_pct.configure(text=f"{pct:.1f}%", fg=pct_col)

                if not self.spark_pts:
                    self.spark_pts.extend([pct] * 44)
                else:
                    self.spark_pts.append(pct)

                ollama_vram = sum(int(m.get("size_vram_bytes") or 0) for m in st.loaded_models)
                llm_vram = min(gpu_snap.vram_used, ollama_vram)
                other_vram = max(0, gpu_snap.vram_used - llm_vram)
                free_vram = max(0, gpu_snap.vram_total - gpu_snap.vram_used)
                llm_pct = (llm_vram / gpu_snap.vram_total) * 100.0

                self.lbl_val_llm.configure(text=f"{llm_vram / GIB:.1f}G")
                self.lbl_val_oth.configure(text=f"{other_vram / GIB:.1f}G")
                self.lbl_val_free.configure(text=f"· Free {free_vram / GIB:.1f}G")

                alloc_w = self.sec_vram.winfo_width()
                if alloc_w > 120:
                    target_w = max(280, alloc_w - 28)
                    self._bar_w = target_w
                    self._spark_w = target_w
                self._update_graphics_images(pct, llm_pct, alert.level)

                sens = []
                if gpu_snap.temp_c is not None:
                    temp_short = f"{gpu_snap.temp_c:.0f}°C"
                    sens.append(temp_short)
                if gpu_snap.power_w is not None:
                    pwr_short = f"{gpu_snap.power_w:.0f}W"
                    sens.append(pwr_short)
                if gpu_snap.gpu_util_pct is not None:
                    sens.append(f"{gpu_snap.gpu_util_pct:.0f}%")
                self.lbl_sensors.configure(text=" · ".join(sens))

            if gpu_snap is not None and gpu_snap.gtt_used is not None:
                lbl_shared = "Shared " if (st.gpu and st.gpu.windows_luid is not None) else "GTT "
                gtt_col = p["warn"] if alert.badge == "SPILLOVER" else p["text_pri"]
                self.lbl_gtt_key.configure(text=lbl_shared)
                self.lbl_gtt_val.configure(text=f"{gpu_snap.gtt_used / GIB:.2f} GB", fg=gtt_col)
                self.lbl_mem_dot.configure(text="·")
            else:
                self.lbl_gtt_key.configure(text="")
                self.lbl_gtt_val.configure(text="")
                self.lbl_mem_dot.configure(text="")

            if ram_snap is not None:
                self.lbl_ram_val.configure(text=f"{ram_snap.used / GIB:.1f}/{ram_snap.total / GIB:.1f} GB")

            # Compact Pill single-row readout
            self.lbl_pill_vram.configure(text=used_short)
            pill_meta: list[str] = []
            if temp_short:
                pill_meta.append(temp_short)
            if pwr_short:
                pill_meta.append(pwr_short)
            if st.loaded_models:
                pill_meta.append(str(st.loaded_models[0].get("name") or "")[:16])
            elif alert.level != "ok":
                pill_meta.append(alert.badge)
            else:
                pill_meta.append("idle")
            self.lbl_pill_meta.configure(
                text=" | " + " | ".join(pill_meta),
                fg=p["danger"] if alert.level == "crit" else (p["warn"] if alert.level == "warn" else p["text_sec"]),
            )

            self._render_loaded(st.loaded_models, st.idle_remaining_sec)
            if self.expanded:
                self._render_procs_widget(st.top_processes)

            dot_col = (
                p["danger"]
                if (alert.level == "crit" or st.run_state == "error")
                else (p["warn"] if (alert.level == "warn" or st.run_state == "running") else p["ok"])
            )
            self.lbl_dot.configure(fg=dot_col)
            self.lbl_pill_dot.configure(fg=dot_col)

            if st.run_state == "running":
                self.lbl_step.configure(text=st.current_step)
                if st.latest_metric:
                    self._set_stat_pair(self.val_prefill, st.latest_metric.get("prefill", "-"))
                    self._set_stat_pair(self.val_gen, st.latest_metric.get("gen", "-"))
                    self._set_stat_pair(self.val_peak, st.latest_metric.get("peak", "-"))
            else:
                self.lbl_step.configure(text="")

            self.root.after(500, self._tick)

        def _close(self) -> None:
            self._alive = False
            self._persist()
            self.ctrl.shutdown()
            try:
                self.root.destroy()
            except tk.TclError:
                pass

        def run(self) -> int:
            self.root.mainloop()
            return 0

    return VramfitTkHud().run()
