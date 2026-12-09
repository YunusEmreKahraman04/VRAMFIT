"""Cross-platform Tkinter floating desktop HUD view backed by HudController."""

from __future__ import annotations

import collections
import ctypes
import json
import logging
import platform
from pathlib import Path
from typing import Any, Callable

from . import GIB
from .hud_common import (
    build_recommended_command,
    clamp_position,
    format_mini_table,
    format_vram_processes_text,
    list_json_reports,
    load_hud_config,
    resolve_asset_path,
    save_hud_config,
    short_gpu_name,
)
from .hud_controller import HudController
from .reports import fmt_gb, fmt_tps, format_markdown_report

logger = logging.getLogger(__name__)

AUTO_UNLOAD_STEPS = (0, 60, 120, 300)

TK_THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#14171c",
        "ol_bg": "#181c22",
        "drawer_bg": "#0e1014",
        "box_bg": "#14161a",
        "ctrl_bg": "#1b1f26",
        "hover_bg": "#242a34",
        "border_out": "#262a31",
        "border_in": "#262a31",
        "text": "#f3f4f6",
        "subtext": "#cbd5e1",
        "muted": "#8b949e",
        "dim": "#6e7681",
        "accent": "#58a6ff",
        "llm_bar": "#58a6ff",
        "cta_bg": "#f3f4f6",
        "cta_fg": "#0e1014",
        "ok": "#3fb950",
        "warn": "#d29922",
        "warn_pulse": "#fbbf24",
        "bad": "#f85149",
        "bad_pulse": "#f87171",
        "bad_text": "#fca5a5",
    },
    "light": {
        "bg": "#ffffff",
        "ol_bg": "#f8fafc",
        "drawer_bg": "#f8fafc",
        "box_bg": "#ffffff",
        "ctrl_bg": "#f1f5f9",
        "hover_bg": "#e2e8f0",
        "border_out": "#cbd5e1",
        "border_in": "#e2e8f0",
        "text": "#0f172a",
        "subtext": "#334155",
        "muted": "#475569",
        "dim": "#64748b",
        "accent": "#2563eb",
        "llm_bar": "#38bdf8",
        "cta_bg": "#0f172a",
        "cta_fg": "#ffffff",
        "ok": "#16a34a",
        "warn": "#d97706",
        "warn_pulse": "#f59e0b",
        "bad": "#dc2626",
        "bad_pulse": "#ef4444",
        "bad_text": "#dc2626",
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


def _enable_windows_taskbar_presence(root: Any) -> None:
    """Ensure borderless overrideredirect(True) window stays visible in Windows Taskbar & Alt+Tab."""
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
        root.withdraw()
        root.after(10, root.deiconify)
    except (AttributeError, OSError) as exc:
        logger.debug("Unable to update Windows taskbar style: %s", exc)


def _ui_fonts() -> tuple[str, str]:
    sys_name = platform.system()
    if sys_name == "Windows":
        return "Segoe UI", "Consolas"
    if sys_name == "Darwin":
        return "Helvetica Neue", "Menlo"
    return "TkDefaultFont", "TkFixedFont"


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
            self.pill_mode: bool = True if force_pill else bool(saved.get("pill_mode", False))
            self.expanded: bool = True if force_expanded else bool(saved.get("expanded", False))
            if force_pill:
                self.expanded = False
            elif force_expanded:
                self.pill_mode = False

            self.auto_unload_sec: int = auto_sec if auto_sec in AUTO_UNLOAD_STEPS else 0
            self.notify_enabled: bool = notify_on
            self.saved_pos = (int(saved["x"]), int(saved["y"])) if ("x" in saved and "y" in saved) else None
            self.spark_pts: collections.deque[float] = collections.deque([0.0] * 38, maxlen=38)
            self.active_report: dict[str, Any] | None = None
            self.active_cmd: str | None = None
            self.selected_gguf: str | None = None
            self.report_paths: list[Path] = []
            self._alive = True
            self._pulse_phase = False
            self._drag_off_x = 0
            self._drag_off_y = 0
            self._last_alert_level = "ok"

            self.root = tk.Tk()
            self.root.title("vramfit HUD")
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
            self._sync_mode_visibility()

            self.root.update_idletasks()
            if self.saved_pos is not None:
                cx, cy = clamp_position(
                    self.saved_pos[0],
                    self.saved_pos[1],
                    max(self.root.winfo_reqwidth(), 336),
                    max(self.root.winfo_reqheight(), 220),
                    0,
                    0,
                    self.root.winfo_screenwidth(),
                    self.root.winfo_screenheight(),
                )
                self.root.geometry(f"+{cx}+{cy}")
            else:
                self._snap_corner("right")

            _enable_windows_taskbar_presence(self.root)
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

        def _bind_drag(self, widget: Any) -> None:
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._do_drag)
            widget.bind("<ButtonRelease-1>", lambda _e: self._persist())

        def _build_ui(self) -> None:
            p = self._pal
            self.outer = tk.Frame(self.root, bg=p["border_out"], padx=1, pady=1)
            self.outer.pack(fill="both", expand=True)
            self.rim = tk.Frame(self.outer, bg=p["border_in"], padx=1, pady=1)
            self.rim.pack(fill="both", expand=True)

            # === COMPACT PILL ===
            self.pill_frame = tk.Frame(self.rim, bg=p["bg"], padx=10, pady=5)
            self.lbl_pill_dot = tk.Label(self.pill_frame, text="●", fg=p["ok"], bg=p["bg"], font=(ui_font, 9))
            self.lbl_pill_dot.pack(side="left")
            self.lbl_pill_text = tk.Label(self.pill_frame, text="-", fg=p["text"], bg=p["bg"], font=(mono_font, 9, "bold"))
            self.lbl_pill_text.pack(side="left", padx=(5, 8))
            self.btn_pill_expand = tk.Button(
                self.pill_frame,
                text="+",
                command=self._toggle_pill,
                relief="flat",
                bd=0,
                padx=5,
                cursor="hand2",
                font=(ui_font, 9, "bold"),
            )
            self.btn_pill_expand.pack(side="right")
            self.btn_pill_eject = tk.Button(
                self.pill_frame,
                text="Eject",
                command=self._on_eject,
                relief="flat",
                bd=0,
                padx=5,
                state="disabled",
                cursor="hand2",
                font=(mono_font, 8, "bold"),
            )
            self.btn_pill_eject.pack(side="right", padx=(0, 4))

            # === FULL OPAQUE CARD ===
            self.body = tk.Frame(self.rim, bg=p["bg"], padx=12, pady=9)

            self.top_bar = tk.Frame(self.body, bg=p["bg"])
            self.top_bar.pack(fill="x", pady=(0, 6))

            self.lbl_dot = tk.Label(self.top_bar, text="●", fg=p["ok"], bg=p["bg"], font=(ui_font, 9))
            self.lbl_dot.pack(side="left")
            self.lbl_brand = tk.Label(self.top_bar, text="VRAMFIT", fg=p["subtext"], bg=p["bg"], font=(ui_font, 9, "bold"))
            self.lbl_brand.pack(side="left", padx=(4, 5))
            self.lbl_alert_chip = tk.Label(self.top_bar, text="", fg=p["warn"], bg=p["bg"], font=(mono_font, 8, "bold"))
            self.lbl_alert_chip.pack(side="left")

            self.header_buttons: list[tk.Button] = []
            for key, txt, cmd in (
                ("close", "×", self._close),
                ("expand", "▴" if self.expanded else "▾", self._toggle_drawer),
                ("pill", "—", self._toggle_pill),
                ("theme", "◐", self._toggle_theme),
                ("pin", "Pin", self._toggle_pin),
                ("right", "→", lambda: self._snap_corner("right")),
                ("left", "←", lambda: self._snap_corner("left")),
            ):
                b = tk.Button(
                    self.top_bar,
                    text=txt,
                    command=cmd,
                    relief="flat",
                    bd=0,
                    padx=4,
                    pady=0,
                    cursor="hand2",
                    font=(ui_font, 8 if key == "pin" else 9, "bold" if key == "close" else "normal"),
                )
                b.pack(side="right", padx=1)
                self.header_buttons.append(b)
                if key == "expand":
                    self.btn_expand = b
                elif key == "pin":
                    self.btn_pin = b
                elif key == "theme":
                    self.btn_theme = b

            self.sep_top = tk.Frame(self.body, height=1)
            self.sep_top.pack(fill="x", pady=(0, 5))

            self.gpu_row = tk.Frame(self.body)
            self.gpu_row.pack(fill="x", pady=(0, 6))
            self.lbl_gpu = tk.Label(self.gpu_row, text=self._gpu_header_text(), font=(ui_font, 9))
            self.lbl_gpu.pack(side="left")
            self.lbl_sensors = tk.Label(self.gpu_row, text="", font=(mono_font, 9, "bold"))
            self.lbl_sensors.pack(side="right")

            self.vrow = tk.Frame(self.body)
            self.vrow.pack(fill="x")
            self.lbl_vram = tk.Label(self.vrow, text="-", font=(mono_font, 11, "bold"))
            self.lbl_vram.pack(side="left")
            self.lbl_vram_pct = tk.Label(self.vrow, text="-", font=(mono_font, 10, "bold"))
            self.lbl_vram_pct.pack(side="right")

            self.vram_canvas = tk.Canvas(self.body, height=10, highlightthickness=1)
            self.vram_canvas.pack(fill="x", pady=(4, 3))
            self.vram_rect_llm = self.vram_canvas.create_rectangle(0, 1, 0, 9, fill=p["llm_bar"], width=0)
            self.vram_rect_other = self.vram_canvas.create_rectangle(0, 1, 0, 9, fill=p["bad"], width=0)

            self.lbl_vram_split = tk.Label(self.body, text="", anchor="w", font=(mono_font, 7))
            self.lbl_vram_split.pack(fill="x", pady=(0, 4))

            self.spark_canvas = tk.Canvas(self.body, height=30, highlightthickness=1)
            self.spark_canvas.pack(fill="x", pady=(0, 4))

            self.lbl_mem2 = tk.Label(self.body, text="RAM: -", anchor="w", font=(mono_font, 8))
            self.lbl_mem2.pack(fill="x", pady=(0, 6))

            self.lrow = tk.Frame(self.body, padx=7, pady=4, highlightthickness=1)
            self.lrow.pack(fill="x", pady=(0, 6))
            self.lbl_loaded = tk.Label(self.lrow, text="VRAM idle · no loaded Ollama model", anchor="w", font=(mono_font, 8))
            self.lbl_loaded.pack(side="left", fill="x", expand=True)
            self.btn_eject = tk.Button(
                self.lrow,
                text="Eject",
                command=self._on_eject,
                relief="flat",
                bd=0,
                padx=5,
                state="disabled",
                cursor="hand2",
                font=(mono_font, 8, "bold"),
            )
            self.btn_eject.pack(side="right")

            self.srow = tk.Frame(self.body)
            self.srow.pack(fill="x", pady=(2, 4))
            self.stat_frames: list[tuple[tk.Frame, tk.Label, tk.Label, str]] = []
            self.val_prefill = self._stat_box(self.srow, "PREFILL", "text")
            self.val_gen = self._stat_box(self.srow, "GEN", "accent")
            self.val_peak = self._stat_box(self.srow, "PEAK", "text")

            self.frow = tk.Frame(self.body)
            self.frow.pack(fill="x", pady=(2, 0))
            self.lbl_sweet = tk.Label(self.frow, text="★ No report yet", font=(mono_font, 8, "bold"))
            self.lbl_sweet.pack(side="left")
            self.lbl_step = tk.Label(self.frow, text="", font=(mono_font, 8))
            self.lbl_step.pack(side="right")

            # Bind dragging across all non-interactive card & pill surfaces
            for w in (
                self.outer,
                self.rim,
                self.pill_frame,
                self.lbl_pill_dot,
                self.lbl_pill_text,
                self.body,
                self.top_bar,
                self.lbl_dot,
                self.lbl_brand,
                self.lbl_alert_chip,
                self.gpu_row,
                self.lbl_gpu,
                self.lbl_sensors,
                self.vrow,
                self.lbl_vram,
                self.lbl_vram_pct,
                self.vram_canvas,
                self.lbl_vram_split,
                self.spark_canvas,
                self.lbl_mem2,
                self.lrow,
                self.lbl_loaded,
                self.srow,
                self.frow,
                self.lbl_sweet,
                self.lbl_step,
            ):
                self._bind_drag(w)
            for sf, stitle, sval, _role in self.stat_frames:
                self._bind_drag(sf)
                self._bind_drag(stitle)
                self._bind_drag(sval)

            # === RECESSED DRAWER ===
            self.drawer = tk.Frame(self.body, padx=6, pady=7)
            self.urow = tk.Frame(self.drawer)
            self.urow.pack(fill="x", pady=(0, 5))
            self.url_var = tk.StringVar(value=self.ctrl.endpoint_url)
            self.ent_url = tk.Entry(self.urow, textvariable=self.url_var, relief="flat", font=(mono_font, 8))
            self.ent_url.pack(side="left", fill="x", expand=True, padx=(0, 4), ipady=2)
            self.ent_url.bind("<Return>", lambda _e: self._on_apply_url())
            self.ent_url.bind("<Button-1>", self._focus_entry)
            self.btn_url_apply = tk.Button(
                self.urow, text="↻", command=self._on_apply_url, relief="flat", padx=6, cursor="hand2", font=(ui_font, 9)
            )
            self.btn_url_apply.pack(side="right")

            self.cmb_gpu: ttk.Combobox | None = None
            if len(self.ctrl.gpus) > 1:
                self.gpu_var = tk.StringVar(value=self.ctrl.gpu.id if self.ctrl.gpu else "")
                self.cmb_gpu = ttk.Combobox(
                    self.drawer,
                    textvariable=self.gpu_var,
                    values=[g.id for g in self.ctrl.gpus],
                    state="readonly",
                )
                self.cmb_gpu.pack(fill="x", pady=(0, 5))
                self.cmb_gpu.bind("<<ComboboxSelected>>", self._on_gpu_changed)

            self.r1 = tk.Frame(self.drawer)
            self.r1.pack(fill="x", pady=(0, 5))
            self.model_var = tk.StringVar(value="qwen3:14b")
            self.cmb_model = ttk.Combobox(self.r1, textvariable=self.model_var, state="readonly", width=15)
            self.cmb_model.pack(side="left", fill="x", expand=True, padx=(0, 4))
            self.btn_gguf = tk.Button(
                self.r1, text="GGUF", command=self._on_pick_gguf, relief="flat", padx=5, cursor="hand2", font=(mono_font, 8)
            )
            self.btn_gguf.pack(side="left", padx=(0, 4))
            self.preset_var = tk.StringVar(value="4K–32K")
            self.cmb_preset = ttk.Combobox(
                self.r1,
                textvariable=self.preset_var,
                values=("4K–32K", "2K–16K", "32K–64K", "Find Max"),
                state="readonly",
                width=9,
            )
            self.cmb_preset.pack(side="right")

            self.r2 = tk.Frame(self.drawer)
            self.r2.pack(fill="x", pady=(0, 5))
            self.btn_start = tk.Button(
                self.r2, text="▶ Run", command=lambda: self._start_bench(None), relief="flat", padx=7, cursor="hand2", font=(ui_font, 8, "bold")
            )
            self.btn_start.pack(side="left", padx=(0, 4))
            self.btn_max = tk.Button(
                self.r2, text="Max Ctx", command=lambda: self._start_bench("Find Max"), relief="flat", padx=6, cursor="hand2", font=(ui_font, 8, "bold")
            )
            self.btn_max.pack(side="left", padx=(0, 4))
            self.btn_stop = tk.Button(
                self.r2, text="■ Stop", command=self.ctrl.stop_bench, relief="flat", padx=7, cursor="hand2", font=(ui_font, 8, "bold")
            )
            self.report_var = tk.StringVar()
            self.cmb_report = ttk.Combobox(self.r2, textvariable=self.report_var, state="readonly", width=10)
            self.cmb_report.pack(side="left", fill="x", expand=True, padx=(0, 4))
            self.cmb_report.bind("<<ComboboxSelected>>", self._on_report_selected)
            self.btn_md = tk.Button(
                self.r2, text="MD", command=self._on_copy_md, relief="flat", padx=5, cursor="hand2", font=(mono_font, 8, "bold")
            )
            self.btn_md.pack(side="right")

            # Command copy strip
            self.cmd_row = tk.Frame(self.drawer, padx=5, pady=3)
            self.lbl_cmd = tk.Label(self.cmd_row, text="", anchor="w", font=(mono_font, 8))
            self.lbl_cmd.pack(side="left", fill="x", expand=True)
            self.btn_copy_cmd = tk.Button(
                self.cmd_row, text="Copy", command=self._on_copy_cmd, relief="flat", padx=6, cursor="hand2", font=(mono_font, 8, "bold")
            )
            self.btn_copy_cmd.pack(side="right")

            self.lbl_table = tk.Label(
                self.drawer,
                text="No measurements yet.",
                justify="left",
                anchor="nw",
                padx=6,
                pady=5,
                font=(mono_font, 8),
            )
            self.lbl_table.pack(fill="x", pady=(0, 5))

            # Top VRAM Processes
            self.pbox = tk.Frame(self.drawer, padx=6, pady=5)
            self.pbox.pack(fill="x", pady=(0, 5))
            self.lbl_procs_hdr = tk.Label(self.pbox, text="TOP VRAM PROCESSES", anchor="w", font=(mono_font, 7, "bold"))
            self.lbl_procs_hdr.pack(fill="x")
            self.lbl_procs = tk.Label(
                self.pbox, text="Scanning GPU processes...", justify="left", anchor="w", font=(mono_font, 8)
            )
            self.lbl_procs.pack(fill="x")

            # Guardrails row
            self.grow = tk.Frame(self.drawer)
            self.grow.pack(fill="x")
            self.btn_auto = tk.Button(
                self.grow, text="", command=self._on_cycle_auto_unload, relief="flat", padx=6, pady=2, cursor="hand2", font=(mono_font, 8)
            )
            self.btn_auto.pack(side="left", fill="x", expand=True, padx=(0, 4))
            self.btn_notify = tk.Button(
                self.grow, text="", command=self._on_toggle_notify, relief="flat", padx=6, pady=2, cursor="hand2", font=(mono_font, 8)
            )
            self.btn_notify.pack(side="right", fill="x", expand=True)
            self._sync_guardrail_buttons()

        def _apply_theme(self) -> None:
            p = self._pal
            self.root.configure(bg=p["border_out"])
            self.outer.configure(bg=p["border_out"])
            if self._last_alert_level == "ok":
                self.rim.configure(bg=p["border_in"])

            self.style.configure(
                "TCombobox",
                fieldbackground=p["box_bg"],
                background=p["ctrl_bg"],
                foreground=p["text"],
                arrowcolor=p["muted"],
                bordercolor=p["border_in"],
                lightcolor=p["border_in"],
                darkcolor=p["border_in"],
            )
            self.style.map(
                "TCombobox",
                fieldbackground=[("readonly", p["box_bg"])],
                foreground=[("readonly", p["text"])],
                selectbackground=[("readonly", p["accent"])],
                selectforeground=[("readonly", "#ffffff")],
            )

            self.pill_frame.configure(bg=p["bg"])
            self.lbl_pill_dot.configure(bg=p["bg"])
            self.lbl_pill_text.configure(bg=p["bg"], fg=p["text"])
            self.btn_pill_expand.configure(bg=p["bg"], fg=p["muted"], activebackground=p["hover_bg"], activeforeground=p["text"])
            self.btn_pill_eject.configure(
                bg=p["bg"], fg=p["warn"], disabledforeground=p["dim"], activebackground=p["hover_bg"], activeforeground=p["warn"]
            )

            self.body.configure(bg=p["bg"])
            self.top_bar.configure(bg=p["bg"])
            self.lbl_dot.configure(bg=p["bg"])
            self.lbl_brand.configure(bg=p["bg"], fg=p["subtext"])
            self.lbl_alert_chip.configure(bg=p["bg"])
            for b in self.header_buttons:
                fg = p["accent"] if (b is self.btn_pin and self.pinned) else p["dim"]
                b.configure(bg=p["bg"], fg=fg, activebackground=p["hover_bg"], activeforeground=p["text"])

            self.sep_top.configure(bg=p["border_in"])
            self.gpu_row.configure(bg=p["bg"])
            self.lbl_gpu.configure(bg=p["bg"], fg=p["subtext"])
            self.lbl_sensors.configure(bg=p["bg"], fg=p["accent"])

            self.vrow.configure(bg=p["bg"])
            self.lbl_vram.configure(bg=p["bg"], fg=p["text"])
            self.lbl_vram_pct.configure(bg=p["bg"], fg=p["text"])

            self.vram_canvas.configure(bg=p["ctrl_bg"], highlightbackground=p["border_in"])
            self.vram_canvas.itemconfigure(self.vram_rect_llm, fill=p["llm_bar"])
            self.vram_canvas.itemconfigure(self.vram_rect_other, fill=p["bad"])
            self.lbl_vram_split.configure(bg=p["bg"], fg=p["muted"])

            self.spark_canvas.configure(bg=p["drawer_bg"], highlightbackground=p["border_in"])
            self.lbl_mem2.configure(bg=p["bg"], fg=p["muted"])

            self.lrow.configure(bg=p["ol_bg"], highlightbackground=p["border_in"])
            self.lbl_loaded.configure(bg=p["ol_bg"], fg=p["dim"])
            self.btn_eject.configure(
                bg=p["ol_bg"], fg=p["warn"], disabledforeground=p["dim"], activebackground=p["hover_bg"], activeforeground=p["warn"]
            )

            self.srow.configure(bg=p["bg"])
            for sf, stitle, sval, role in self.stat_frames:
                sf.configure(bg=p["bg"])
                stitle.configure(bg=p["bg"], fg=p["dim"])
                sval.configure(bg=p["bg"], fg=p[role])

            self.frow.configure(bg=p["bg"])
            self.lbl_sweet.configure(bg=p["bg"], fg=p["text"])
            self.lbl_step.configure(bg=p["bg"], fg=p["muted"])

            self.drawer.configure(bg=p["drawer_bg"])
            self.urow.configure(bg=p["drawer_bg"])
            self.ent_url.configure(bg=p["box_bg"], fg=p["text"], insertbackground=p["accent"])
            self.btn_url_apply.configure(bg=p["box_bg"], fg=p["text"], activebackground=p["hover_bg"], activeforeground=p["text"])
            self.r1.configure(bg=p["drawer_bg"])
            self.btn_gguf.configure(bg=p["box_bg"], fg=p["muted"], activebackground=p["hover_bg"], activeforeground=p["text"])
            self.r2.configure(bg=p["drawer_bg"])
            self.btn_start.configure(bg=p["cta_bg"], fg=p["cta_fg"], activebackground=p["accent"], activeforeground="#ffffff")
            self.btn_max.configure(bg=p["ctrl_bg"], fg=p["accent"], activebackground=p["hover_bg"], activeforeground=p["accent"])
            self.btn_stop.configure(bg=p["bad"], fg="#ffffff", activebackground=p["bad_pulse"], activeforeground="#ffffff")
            self.btn_md.configure(bg=p["box_bg"], fg=p["text"], activebackground=p["hover_bg"], activeforeground=p["text"])

            self.cmd_row.configure(bg=p["box_bg"])
            self.lbl_cmd.configure(bg=p["box_bg"], fg=p["muted"])
            self.btn_copy_cmd.configure(bg=p["ctrl_bg"], fg=p["accent"], activebackground=p["hover_bg"], activeforeground=p["accent"])

            self.lbl_table.configure(bg=p["box_bg"], fg=p["text"])
            self.pbox.configure(bg=p["box_bg"])
            self.lbl_procs_hdr.configure(bg=p["box_bg"], fg=p["dim"])
            self.lbl_procs.configure(bg=p["box_bg"], fg=p["muted"])
            self.grow.configure(bg=p["drawer_bg"])
            self.btn_auto.configure(bg=p["box_bg"], activebackground=p["hover_bg"])
            self.btn_notify.configure(bg=p["box_bg"], activebackground=p["hover_bg"])
            self._sync_guardrail_buttons()
            self._draw_sparkline(self._last_alert_level)

        def _focus_entry(self, _ev: Any) -> None:
            try:
                self.root.focus_force()
                self.ent_url.focus_set()
            except tk.TclError:
                pass

        def _gpu_header_text(self) -> str:
            g = self.ctrl.gpu
            return f"{short_gpu_name(g.name)} · {g.vram_total / GIB:.0f}G" if g else "No GPU sensor"

        def _stat_box(self, parent: tk.Frame, title: str, accent_role: str) -> tk.Label:
            f = tk.Frame(parent, padx=5, pady=2)
            f.pack(side="left", fill="x", expand=True)
            t = tk.Label(f, text=title, anchor="w", font=(mono_font, 7, "bold"))
            t.pack(fill="x")
            v = tk.Label(f, text="-", anchor="w", font=(mono_font, 9, "bold"))
            v.pack(fill="x")
            self.stat_frames.append((f, t, v, accent_role))
            return v

        def _sync_guardrail_buttons(self) -> None:
            p = self._pal
            if self.auto_unload_sec > 0:
                self.btn_auto.configure(text=f"Auto-Unload: {self.auto_unload_sec // 60}m", fg=p["accent"])
            else:
                self.btn_auto.configure(text="Auto-Unload: Off", fg=p["muted"])
            if self.notify_enabled:
                self.btn_notify.configure(text="Alerts: On", fg=p["accent"])
            else:
                self.btn_notify.configure(text="Alerts: Off", fg=p["muted"])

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

        def _sync_mode_visibility(self) -> None:
            if self.pill_mode:
                self.body.pack_forget()
                self.pill_frame.pack(fill="both", expand=True)
                self.ctrl.set_processes_polling(False)
            else:
                self.pill_frame.pack_forget()
                self.body.pack(fill="both", expand=True)
                if self.expanded:
                    self.drawer.pack(fill="x", pady=(6, 0))
                    self.btn_expand.configure(text="▴")
                    self.ctrl.set_processes_polling(True)
                else:
                    self.drawer.pack_forget()
                    self.btn_expand.configure(text="▾")
                    self.ctrl.set_processes_polling(False)

        def _toggle_pill(self) -> None:
            self.pill_mode = not self.pill_mode
            self._sync_mode_visibility()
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
            w = max(self.root.winfo_width(), self.root.winfo_reqwidth(), 336)
            x = 16 if side == "left" else max(16, sw - w - 16)
            self.root.geometry(f"+{x}+24")
            self._persist()

        def _toggle_pin(self) -> None:
            self.pinned = not self.pinned
            self.root.attributes("-topmost", self.pinned)
            p = self._pal
            self.btn_pin.configure(fg=p["accent"] if self.pinned else p["dim"])
            self._persist()

        def _toggle_drawer(self) -> None:
            self.expanded = not self.expanded
            if self.expanded:
                self.ctrl.refresh_processes_now_async()
            self._sync_mode_visibility()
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
            self.ctrl.set_gpu_by_id(self.gpu_var.get())
            self.lbl_gpu.configure(text=self._gpu_header_text())
            self.ctrl.refresh_processes_now_async()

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
                self.btn_eject.configure(state="disabled")
                self.btn_pill_eject.configure(state="disabled")
                self.lbl_loaded.configure(text="Unloading VRAM...", fg=self._pal["warn"])

        def _render_loaded(self, models: list[dict[str, Any]], idle_rem: int | None) -> None:
            if not self._alive:
                return
            p = self._pal
            if not models:
                self.lbl_loaded.configure(text="VRAM idle · no loaded Ollama model", fg=p["dim"])
                self.btn_eject.configure(state="disabled")
                self.btn_pill_eject.configure(state="disabled")
                return
            m = models[0]
            gb = m["size_vram_bytes"] / GIB
            pct = m["gpu_pct"]
            idle_tag = f" · {idle_rem // 60}:{idle_rem % 60:02d}" if idle_rem is not None else ""
            if pct < 98.0:
                self.lbl_loaded.configure(text=f"! {m['name']} · {pct:.0f}% GPU · {gb:.1f}G{idle_tag}", fg=p["warn"])
            else:
                self.lbl_loaded.configure(text=f"● {m['name']} · 100% GPU · {gb:.1f}G{idle_tag}", fg=p["ok"])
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
                text=f"★ Sweet Spot · ctx={sw['context']} · {fmt_tps(sw.get('gen_tps'))}" if sw else "★ No Sweet Spot"
            )
            self.lbl_table.configure(text=format_mini_table(results, sw))
            self.active_cmd = build_recommended_command(data)
            if self.active_cmd:
                self.lbl_cmd.configure(text=self.active_cmd[:42] + ("…" if len(self.active_cmd) > 42 else ""))
                self.cmd_row.pack(fill="x", pady=(0, 5), before=self.lbl_table)
            else:
                self.cmd_row.pack_forget()

        def _start_bench(self, forced_preset: str | None) -> None:
            model = self.model_var.get() or "qwen3:14b"
            preset = forced_preset or self.preset_var.get()
            gguf = self.selected_gguf if model.startswith("[GGUF] ") else None
            started = self.ctrl.start_bench(
                model=model,
                preset=preset,
                gguf_path=gguf,
                on_table=lambda txt: self._schedule_ui(lambda t=txt: self.lbl_table.configure(text=t)),
                on_finish=lambda rc, out_p: self._schedule_ui(lambda r=rc, op=out_p: self._on_finished(r, op)),
            )
            if started:
                self.btn_start.pack_forget()
                self.btn_max.pack_forget()
                self.btn_stop.pack(side="left", padx=(0, 4), before=self.cmb_report)
                self.lbl_table.configure(text=f"Running: {model} ({preset})\n...")

        def _on_finished(self, _rc: int, out_path: Path) -> None:
            if not self._alive:
                return
            self.btn_stop.pack_forget()
            self.btn_start.pack(side="left", padx=(0, 4), before=self.cmb_report)
            self.btn_max.pack(side="left", padx=(0, 4), before=self.cmb_report)
            if out_path.is_file():
                self._load_reports_and_latest(select_name=out_path.name)

        def _draw_sparkline(self, alert_level: str) -> None:
            p = self._pal
            c = self.spark_canvas
            c.delete("all")
            cw = c.winfo_width()
            ch = c.winfo_height()
            if cw <= 10:
                cw = 304
            if ch <= 10:
                ch = 30
            pts = list(self.spark_pts)
            if len(pts) < 2:
                return
            line_col = p["bad"] if alert_level == "crit" else (p["warn"] if alert_level == "warn" else p["accent"])
            pad_x, top_pad, bot_pad = 6.0, 5.0, 4.0
            usable_w = max(10.0, cw - pad_x * 2)
            usable_h = max(6.0, ch - top_pad - bot_pad)
            coords: list[float] = []
            n_seg = len(pts) - 1
            for i, val in enumerate(pts):
                x = pad_x + (i / n_seg) * usable_w
                norm = max(0.0, min(1.0, val / 100.0))
                y = top_pad + (1.0 - norm) * usable_h
                coords.extend((x, y))
            c.create_line(*coords, fill=line_col, width=1.6, smooth=False)
            tip_x, tip_y = coords[-2], coords[-1]
            c.create_oval(tip_x - 2.5, tip_y - 2.5, tip_x + 2.5, tip_y + 2.5, fill=line_col, outline="")

        def _tick(self) -> None:
            if not self._alive:
                return
            p = self._pal
            st = self.ctrl.snapshot()
            gpu_snap, ram_snap = st.gpu_snap, st.ram_snap
            alert = st.alert
            self._last_alert_level = alert.level

            # Alert border pulse
            if alert.level == "crit":
                self._pulse_phase = not self._pulse_phase
                self.rim.configure(bg=p["bad_pulse"] if self._pulse_phase else p["bad"])
                self.lbl_alert_chip.configure(text=f"[{alert.badge}]", fg=p["bad_text"])
            elif alert.level == "warn":
                self._pulse_phase = not self._pulse_phase
                self.rim.configure(bg=p["warn_pulse"] if self._pulse_phase else p["warn"])
                self.lbl_alert_chip.configure(text=f"[{alert.badge}]", fg=p["warn"])
            else:
                self.rim.configure(bg=p["border_in"])
                self.lbl_alert_chip.configure(text="")

            used_short = "-"
            temp_short = ""
            pwr_short = ""
            if gpu_snap is not None and gpu_snap.vram_total > 0:
                used_g = gpu_snap.vram_used / GIB
                tot_g = gpu_snap.vram_total / GIB
                pct = (gpu_snap.vram_used / gpu_snap.vram_total) * 100.0
                used_short = f"{used_g:.1f}/{tot_g:.1f} GB"
                self.lbl_vram.configure(text=f"{used_g:.2f} / {tot_g:.2f} GB")
                self.lbl_vram_pct.configure(
                    text=f"{pct:.1f}%", fg=p["bad"] if pct >= 92 else (p["warn"] if pct >= 85 else p["text"])
                )
                cw = self.vram_canvas.winfo_width()
                if cw <= 10:
                    cw = 304
                ollama_vram = sum(int(m.get("size_vram_bytes") or 0) for m in st.loaded_models)
                llm_vram = min(gpu_snap.vram_used, ollama_vram)
                other_vram = max(0, gpu_snap.vram_used - llm_vram)
                free_vram = max(0, gpu_snap.vram_total - gpu_snap.vram_used)
                llm_w = int((llm_vram / gpu_snap.vram_total) * cw)
                tot_w = int((pct / 100.0) * cw)
                gap = 2 if (llm_w > 1 and tot_w - llm_w > 1) else 0
                self.vram_canvas.coords(self.vram_rect_llm, 0, 1, llm_w, 9)
                self.vram_canvas.coords(self.vram_rect_other, min(tot_w, llm_w + gap), 1, tot_w, 9)
                self.lbl_vram_split.configure(
                    text=f"Ollama {llm_vram / GIB:.1f}G · Other {other_vram / GIB:.1f}G · Free {free_vram / GIB:.1f}G"
                )
                self.spark_pts.append(pct)
                self._draw_sparkline(alert.level)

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

            parts = []
            if gpu_snap is not None and gpu_snap.gtt_used is not None:
                parts.append(f"GTT {gpu_snap.gtt_used / GIB:.2f} GB")
            if ram_snap is not None:
                parts.append(f"RAM {ram_snap.used / GIB:.1f}/{ram_snap.total / GIB:.1f} GB")
            if parts:
                self.lbl_mem2.configure(text="  ·  ".join(parts))

            pill_parts = [used_short]
            if temp_short:
                pill_parts.append(temp_short)
            if pwr_short:
                pill_parts.append(pwr_short)
            if st.loaded_models:
                pill_parts.append(str(st.loaded_models[0].get("name") or "")[:16])
            elif alert.level != "ok":
                pill_parts.append(alert.badge)
            else:
                pill_parts.append("idle")
            self.lbl_pill_text.configure(text=" · ".join(pill_parts))

            self._render_loaded(st.loaded_models, st.idle_remaining_sec)
            if self.expanded:
                self.lbl_procs.configure(text=format_vram_processes_text(st.top_processes))

            dot_col = (
                p["bad"]
                if (alert.level == "crit" or st.run_state == "error")
                else (p["warn"] if (alert.level == "warn" or st.run_state == "running") else p["ok"])
            )
            self.lbl_dot.configure(fg=dot_col)
            self.lbl_pill_dot.configure(fg=dot_col)

            if st.run_state == "running":
                self.lbl_step.configure(text=st.current_step)
                if st.latest_metric:
                    self.val_prefill.configure(text=st.latest_metric.get("prefill", "-"))
                    self.val_gen.configure(text=st.latest_metric.get("gen", "-"))
                    self.val_peak.configure(text=st.latest_metric.get("peak", "-"))
            else:
                self.lbl_step.configure(text="")

            self.root.after(600, self._tick)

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
