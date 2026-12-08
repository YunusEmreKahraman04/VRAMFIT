"""Cross-platform opaque Tkinter Obsidian Telemetry HUD view backed by HudController."""

from __future__ import annotations

import collections
import json
import logging
from pathlib import Path
from typing import Any

from . import GIB
from .hud_common import (
    build_recommended_command,
    clamp_position,
    format_mini_table,
    format_vram_processes_text,
    list_json_reports,
    load_hud_config,
    render_sparkline,
    resolve_asset_path,
    save_hud_config,
    short_gpu_name,
)
from .hud_controller import HudController
from .reports import fmt_gb, fmt_tps, format_markdown_report

logger = logging.getLogger(__name__)

AUTO_UNLOAD_STEPS = (0, 60, 120, 300)


def run_tk_hud(endpoint_url: str, gpu_selector: str | None, force_theme: str | None = None) -> int:
    import tkinter as tk
    from tkinter import filedialog, ttk

    saved_init = load_hud_config()
    theme = force_theme if force_theme in ("dark", "light") else str(saved_init.get("theme") or "dark")
    is_light = theme == "light"

    BG = "#ffffff" if is_light else "#14171c"
    OL_BG = "#f8fafc" if is_light else "#181c22"
    DRAWER_BG = "#f8fafc" if is_light else "#0e1014"
    BOX_BG = "#ffffff" if is_light else "#14161a"
    CTRL_BG = "#f1f5f9" if is_light else "#1b1f26"
    BORDER_OUT = "#cbd5e1" if is_light else "#262a31"
    BORDER_IN = "#e2e8f0" if is_light else "#262a31"
    TEXT = "#0f172a" if is_light else "#f3f4f6"
    MUTED = "#475569" if is_light else "#8b949e"
    DIM = "#64748b" if is_light else "#6e7681"
    ACCENT = "#2563eb" if is_light else "#58a6ff"
    CYAN = ACCENT
    CTA_BG = "#0f172a" if is_light else "#f3f4f6"
    CTA_FG = "#ffffff" if is_light else "#0e1014"
    OK = "#16a34a" if is_light else "#3fb950"
    WARN = "#d97706" if is_light else "#d29922"
    BAD = "#dc2626" if is_light else "#f85149"
    SWEET = TEXT

    class VramfitTkHud:
        def __init__(self) -> None:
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

            self.pinned: bool = bool(saved.get("pinned", True))
            self.pill_mode: bool = bool(saved.get("pill_mode", False))
            self.expanded: bool = bool(saved.get("expanded", False))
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
            self._drag_x = 0
            self._drag_y = 0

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
            self.root.configure(bg=BORDER_OUT)

            self._build_ui()
            self._load_reports_and_latest()
            self._trigger_model_refresh()
            self._sync_mode_visibility()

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

        def _build_ui(self) -> None:
            self.outer = tk.Frame(self.root, bg=BORDER_OUT, padx=1, pady=1)
            self.outer.pack(fill="both", expand=True)
            self.rim = tk.Frame(self.outer, bg=BORDER_IN, padx=1, pady=1)
            self.rim.pack(fill="both", expand=True)

            # === COMPACT PILL ===
            self.pill_frame = tk.Frame(self.rim, bg=BG, padx=10, pady=5)
            self.lbl_pill_dot = tk.Label(self.pill_frame, text="●", fg=OK, bg=BG, font=("TkDefaultFont", 9))
            self.lbl_pill_dot.pack(side="left")
            self.lbl_pill_text = tk.Label(self.pill_frame, text="-", fg=TEXT, bg=BG, font=("TkFixedFont", 9, "bold"))
            self.lbl_pill_text.pack(side="left", padx=(5, 8))
            tk.Button(
                self.pill_frame, text="⤢", command=self._toggle_pill, bg=BG, fg=MUTED,
                activebackground="#1e293b", activeforeground=TEXT, relief="flat", bd=0, padx=4,
            ).pack(side="right")
            self.btn_pill_eject = tk.Button(
                self.pill_frame, text="⏏", command=self._on_eject, bg=BG, fg=WARN,
                activebackground="#1e293b", activeforeground=WARN, relief="flat", bd=0, padx=4, state="disabled",
            )
            self.btn_pill_eject.pack(side="right", padx=(0, 2))

            # === FULL OPAQUE CARD ===
            self.body = tk.Frame(self.rim, bg=BG, padx=12, pady=9, width=330)

            for w in (self.outer, self.rim, self.pill_frame, self.body):
                w.bind("<ButtonPress-1>", self._start_drag)
                w.bind("<B1-Motion>", self._do_drag)
                w.bind("<ButtonRelease-1>", lambda _e: self._persist())

            top = tk.Frame(self.body, bg=BG)
            top.pack(fill="x", pady=(0, 6))
            top.bind("<ButtonPress-1>", self._start_drag)
            top.bind("<B1-Motion>", self._do_drag)

            self.lbl_dot = tk.Label(top, text="●", fg=OK, bg=BG, font=("TkDefaultFont", 9))
            self.lbl_dot.pack(side="left")
            tk.Label(top, text="VRAMFIT", fg="#cbd5e1", bg=BG, font=("TkDefaultFont", 9, "bold")).pack(side="left", padx=(4, 4))
            self.lbl_alert_chip = tk.Label(top, text="", fg=WARN, bg=BG, font=("TkFixedFont", 8, "bold"))
            self.lbl_alert_chip.pack(side="left")

            for txt, cmd in (
                ("✕", self._close),
                ("▴" if self.expanded else "▾", self._toggle_drawer),
                ("▬", self._toggle_pill),
                ("📌", self._toggle_pin),
                ("↦", lambda: self._snap_corner("right")),
                ("↤", lambda: self._snap_corner("left")),
            ):
                b = tk.Button(
                    top, text=txt, command=cmd, bg=BG, fg=DIM,
                    activebackground="#1e293b", activeforeground=TEXT,
                    relief="flat", bd=0, padx=4, pady=0, font=("TkDefaultFont", 9),
                )
                b.pack(side="right", padx=1)
                if txt in ("▴", "▾"):
                    self.btn_expand = b

            tk.Frame(self.body, bg=BORDER_IN, height=1).pack(fill="x", pady=(0, 5))

            gpu_row = tk.Frame(self.body, bg=BG)
            gpu_row.pack(fill="x", pady=(0, 6))
            self.lbl_gpu = tk.Label(gpu_row, text=self._gpu_header_text(), fg="#cbd5e1", bg=BG, font=("TkDefaultFont", 9))
            self.lbl_gpu.pack(side="left")
            self.lbl_sensors = tk.Label(gpu_row, text="", fg=CYAN, bg=BG, font=("TkFixedFont", 9, "bold"))
            self.lbl_sensors.pack(side="right")

            vrow = tk.Frame(self.body, bg=BG)
            vrow.pack(fill="x")
            self.lbl_vram = tk.Label(vrow, text="-", fg=TEXT, bg=BG, font=("TkFixedFont", 11, "bold"))
            self.lbl_vram.pack(side="left")
            self.lbl_vram_pct = tk.Label(vrow, text="-", fg=OK, bg=BG, font=("TkFixedFont", 10, "bold"))
            self.lbl_vram_pct.pack(side="right")

            self.vram_canvas = tk.Canvas(self.body, height=9, bg=CTRL_BG, highlightthickness=1, highlightbackground=BORDER_IN)
            self.vram_canvas.pack(fill="x", pady=(4, 5))
            self.vram_rect_llm = self.vram_canvas.create_rectangle(0, 1, 0, 8, fill="#38bdf8" if is_light else "#58a6ff", width=0)
            self.vram_rect_other = self.vram_canvas.create_rectangle(0, 1, 0, 8, fill=BAD, width=0)

            self.lbl_spark = tk.Label(self.body, text="▁" * 38, fg=CYAN, bg=BOX_BG, anchor="w", padx=6, pady=3, font=("TkFixedFont", 9))
            self.lbl_spark.pack(fill="x", pady=(0, 4))

            self.lbl_mem2 = tk.Label(self.body, text="RAM: -", fg=MUTED, bg=BG, anchor="w", font=("TkFixedFont", 8))
            self.lbl_mem2.pack(fill="x", pady=(0, 6))

            lrow = tk.Frame(self.body, bg=OL_BG, padx=7, pady=4, highlightthickness=1, highlightbackground=BORDER_IN)
            lrow.pack(fill="x", pady=(0, 6))
            self.lbl_loaded = tk.Label(lrow, text="VRAM idle · no loaded Ollama model", fg=DIM, bg=OL_BG, anchor="w", font=("TkFixedFont", 8))
            self.lbl_loaded.pack(side="left", fill="x", expand=True)
            self.btn_eject = tk.Button(lrow, text="⏏", command=self._on_eject, bg=OL_BG, fg=WARN, relief="flat", bd=0, padx=5, state="disabled")
            self.btn_eject.pack(side="right")

            srow = tk.Frame(self.body, bg=BG)
            srow.pack(fill="x", pady=(2, 4))
            self.val_prefill = self._stat_box(srow, "PREFILL", TEXT)
            self.val_gen = self._stat_box(srow, "GEN", CYAN)
            self.val_peak = self._stat_box(srow, "PEAK", TEXT)

            frow = tk.Frame(self.body, bg=BG)
            frow.pack(fill="x", pady=(2, 0))
            self.lbl_sweet = tk.Label(frow, text="★ No report yet", fg=SWEET, bg=BG, font=("TkFixedFont", 8, "bold"))
            self.lbl_sweet.pack(side="left")
            self.lbl_step = tk.Label(frow, text="", fg=MUTED, bg=BG, font=("TkFixedFont", 8))
            self.lbl_step.pack(side="right")

            # === RECESSED DRAWER ===
            self.drawer = tk.Frame(self.body, bg=DRAWER_BG, padx=6, pady=7)
            urow = tk.Frame(self.drawer, bg=DRAWER_BG)
            urow.pack(fill="x", pady=(0, 5))
            self.url_var = tk.StringVar(value=self.ctrl.endpoint_url)
            ent = tk.Entry(urow, textvariable=self.url_var, bg=BOX_BG, fg=TEXT, insertbackground=ACCENT, relief="flat")
            ent.pack(side="left", fill="x", expand=True, padx=(0, 4))
            ent.bind("<Return>", lambda _e: self._on_apply_url())
            tk.Button(urow, text="↻", command=self._on_apply_url, bg=BOX_BG, fg=TEXT, relief="flat", padx=5).pack(side="right")

            if len(self.ctrl.gpus) > 1:
                self.gpu_var = tk.StringVar(value=self.ctrl.gpu.id if self.ctrl.gpu else "")
                cmb_g = ttk.Combobox(
                    self.drawer,
                    textvariable=self.gpu_var,
                    values=[g.id for g in self.ctrl.gpus],
                    state="readonly",
                )
                cmb_g.pack(fill="x", pady=(0, 5))
                cmb_g.bind("<<ComboboxSelected>>", self._on_gpu_changed)

            r1 = tk.Frame(self.drawer, bg=DRAWER_BG)
            r1.pack(fill="x", pady=(0, 5))
            self.model_var = tk.StringVar(value="qwen3:14b")
            self.cmb_model = ttk.Combobox(r1, textvariable=self.model_var, state="readonly", width=15)
            self.cmb_model.pack(side="left", fill="x", expand=True, padx=(0, 4))
            tk.Button(r1, text="GGUF", command=self._on_pick_gguf, bg=BOX_BG, fg=MUTED, relief="flat", padx=4).pack(side="left", padx=(0, 4))
            self.preset_var = tk.StringVar(value="4K–32K")
            self.cmb_preset = ttk.Combobox(
                r1, textvariable=self.preset_var, values=("4K–32K", "2K–16K", "32K–64K", "Find Max"), state="readonly", width=9
            )
            self.cmb_preset.pack(side="right")

            r2 = tk.Frame(self.drawer, bg=DRAWER_BG)
            r2.pack(fill="x", pady=(0, 5))
            self.btn_start = tk.Button(r2, text="▶ Run", command=lambda: self._start_bench(None), bg=CTA_BG, fg=CTA_FG, relief="flat", padx=7)
            self.btn_start.pack(side="left", padx=(0, 4))
            self.btn_max = tk.Button(r2, text="⚡ Max Ctx", command=lambda: self._start_bench("Find Max"), bg=CTRL_BG, fg=ACCENT, relief="flat", padx=6)
            self.btn_max.pack(side="left", padx=(0, 4))
            self.btn_stop = tk.Button(r2, text="■ Stop", command=self.ctrl.stop_bench, bg=BAD, fg="#ffffff", relief="flat", padx=7)
            self.report_var = tk.StringVar()
            self.cmb_report = ttk.Combobox(r2, textvariable=self.report_var, state="readonly", width=10)
            self.cmb_report.pack(side="left", fill="x", expand=True, padx=(0, 4))
            self.cmb_report.bind("<<ComboboxSelected>>", self._on_report_selected)
            self.btn_md = tk.Button(r2, text="MD", command=self._on_copy_md, bg=BOX_BG, fg=TEXT, relief="flat", padx=5)
            self.btn_md.pack(side="right")

            # Command copy strip
            self.cmd_row = tk.Frame(self.drawer, bg=BOX_BG, padx=5, pady=3)
            self.lbl_cmd = tk.Label(self.cmd_row, text="", fg=MUTED, bg=BOX_BG, anchor="w", font=("TkFixedFont", 8))
            self.lbl_cmd.pack(side="left", fill="x", expand=True)
            self.btn_copy_cmd = tk.Button(self.cmd_row, text="⧉ Copy", command=self._on_copy_cmd, bg=BG, fg=CYAN, relief="flat", padx=5)
            self.btn_copy_cmd.pack(side="right")

            self.lbl_table = tk.Label(
                self.drawer, text="No measurements yet.", fg=TEXT, bg=BOX_BG,
                justify="left", anchor="nw", padx=6, pady=5, font=("TkFixedFont", 8),
            )
            self.lbl_table.pack(fill="x", pady=(0, 5))

            # Top VRAM Processes
            pbox = tk.Frame(self.drawer, bg=BOX_BG, padx=6, pady=5)
            pbox.pack(fill="x", pady=(0, 5))
            tk.Label(pbox, text="TOP VRAM PROCESSES", fg=DIM, bg=BOX_BG, anchor="w", font=("TkFixedFont", 7, "bold")).pack(fill="x")
            self.lbl_procs = tk.Label(pbox, text="Scanning GPU processes...", fg=MUTED, bg=BOX_BG, justify="left", anchor="w", font=("TkFixedFont", 8))
            self.lbl_procs.pack(fill="x")

            # Guardrails row
            grow = tk.Frame(self.drawer, bg=DRAWER_BG)
            grow.pack(fill="x")
            self.btn_auto = tk.Button(grow, text="", command=self._on_cycle_auto_unload, bg=BOX_BG, fg=MUTED, relief="flat", padx=6, pady=2, font=("TkFixedFont", 8))
            self.btn_auto.pack(side="left", fill="x", expand=True, padx=(0, 4))
            self.btn_notify = tk.Button(grow, text="", command=self._on_toggle_notify, bg=BOX_BG, fg=MUTED, relief="flat", padx=6, pady=2, font=("TkFixedFont", 8))
            self.btn_notify.pack(side="right", fill="x", expand=True)
            self._sync_guardrail_buttons()

        def _gpu_header_text(self) -> str:
            g = self.ctrl.gpu
            return f"{short_gpu_name(g.name)} · {g.vram_total / GIB:.0f}G" if g else "No GPU sensor"

        def _stat_box(self, parent: tk.Frame, title: str, accent: str) -> tk.Label:
            f = tk.Frame(parent, bg=BG, padx=5, pady=2)
            f.pack(side="left", fill="x", expand=True)
            tk.Label(f, text=title, fg=DIM, bg=BG, anchor="w", font=("TkFixedFont", 7, "bold")).pack(fill="x")
            v = tk.Label(f, text="-", fg=accent, bg=BG, anchor="w", font=("TkFixedFont", 9, "bold"))
            v.pack(fill="x")
            return v

        def _sync_guardrail_buttons(self) -> None:
            if self.auto_unload_sec > 0:
                self.btn_auto.configure(text=f"⏱ Auto-Unload: {self.auto_unload_sec // 60}m", fg=CYAN)
            else:
                self.btn_auto.configure(text="⏱ Auto-Unload: Off", fg=MUTED)
            if self.notify_enabled:
                self.btn_notify.configure(text="🔔 Alerts: On", fg=CYAN)
            else:
                self.btn_notify.configure(text="🔕 Alerts: Off", fg=MUTED)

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
            self._drag_x, self._drag_y = ev.x, ev.y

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

        def _toggle_pin(self) -> None:
            self.pinned = not self.pinned
            self.root.attributes("-topmost", self.pinned)
            self._persist()

        def _toggle_drawer(self) -> None:
            self.expanded = not self.expanded
            if self.expanded:
                self.ctrl.refresh_processes_now_async()
            self._sync_mode_visibility()
            self._persist()

        def _persist(self) -> None:
            save_hud_config(
                {
                    "x": self.root.winfo_x(),
                    "y": self.root.winfo_y(),
                    "pinned": self.pinned,
                    "expanded": self.expanded,
                    "pill_mode": self.pill_mode,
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
            path = filedialog.askopenfilename(title="Select GGUF model", filetypes=[("GGUF models", "*.gguf"), ("All files", "*.*")])
            if path:
                self.selected_gguf = path
                tag = f"[GGUF] {Path(path).name}"
                vals = list(self.cmb_model["values"])
                self.cmb_model["values"] = [tag] + [v for v in vals if v != tag]
                self.model_var.set(tag)

        def _trigger_model_refresh(self) -> None:
            self.ctrl.refresh_models_async(lambda m: self.root.after(0, self._set_models, m or ["qwen3:14b"]))

        def _set_models(self, models: list[str]) -> None:
            self.cmb_model["values"] = models
            pick = next((m for m in models if "qwen3:14b" in m), models[0])
            self.model_var.set(pick)
            self.selected_gguf = None

        def _on_eject(self) -> None:
            if self.ctrl.unload_models_async(lambda m: self.root.after(0, self._render_loaded, m, None)):
                self.btn_eject.configure(state="disabled")
                self.btn_pill_eject.configure(state="disabled")
                self.lbl_loaded.configure(text="Unloading VRAM...", fg=WARN)

        def _render_loaded(self, models: list[dict[str, Any]], idle_rem: int | None) -> None:
            if not models:
                self.lbl_loaded.configure(text="VRAM idle · no loaded Ollama model", fg=DIM)
                self.btn_eject.configure(state="disabled")
                self.btn_pill_eject.configure(state="disabled")
                return
            m = models[0]
            gb = m["size_vram_bytes"] / GIB
            pct = m["gpu_pct"]
            idle_tag = f" · ⏱{idle_rem // 60}:{idle_rem % 60:02d}" if idle_rem is not None else ""
            if pct < 98.0:
                self.lbl_loaded.configure(text=f"⚠ {m['name']} · {pct:.0f}% GPU · {gb:.1f}G{idle_tag}", fg=WARN)
            else:
                self.lbl_loaded.configure(text=f"● {m['name']} · 100% GPU · {gb:.1f}G{idle_tag}", fg=OK)
            self.btn_eject.configure(state="normal")
            self.btn_pill_eject.configure(state="normal")

        def _on_copy_md(self) -> None:
            if not self.active_report:
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(format_markdown_report(self.active_report))
            self.btn_md.configure(text="✓ MD")
            self.root.after(1500, lambda: self.btn_md.configure(text="MD"))

        def _on_copy_cmd(self) -> None:
            if not self.active_cmd:
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(self.active_cmd)
            self.btn_copy_cmd.configure(text="✓ Copied")
            self.root.after(1500, lambda: self.btn_copy_cmd.configure(text="⧉ Copy"))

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
                on_table=lambda txt: self.root.after(0, lambda t=txt: self.lbl_table.configure(text=t)),
                on_finish=lambda rc, out_p: self.root.after(0, self._on_finished, rc, out_p),
            )
            if started:
                self.btn_start.pack_forget()
                self.btn_max.pack_forget()
                self.btn_stop.pack(side="left", padx=(0, 4), before=self.cmb_report)
                self.lbl_table.configure(text=f"Running: {model} ({preset})\n...")

        def _on_finished(self, _rc: int, out_path: Path) -> None:
            self.btn_stop.pack_forget()
            self.btn_start.pack(side="left", padx=(0, 4), before=self.cmb_report)
            self.btn_max.pack(side="left", padx=(0, 4), before=self.cmb_report)
            if out_path.is_file():
                self._load_reports_and_latest(select_name=out_path.name)

        def _tick(self) -> None:
            if not self._alive:
                return
            st = self.ctrl.snapshot()
            gpu_snap, ram_snap = st.gpu_snap, st.ram_snap
            alert = st.alert

            # Alert border pulse
            if alert.level == "crit":
                self._pulse_phase = not self._pulse_phase
                self.rim.configure(bg="#f87171" if self._pulse_phase else BAD)
                self.lbl_alert_chip.configure(text=f"[{alert.badge}]", fg="#fca5a5")
            elif alert.level == "warn":
                self._pulse_phase = not self._pulse_phase
                self.rim.configure(bg="#fbbf24" if self._pulse_phase else WARN)
                self.lbl_alert_chip.configure(text=f"[{alert.badge}]", fg=WARN)
            else:
                self.rim.configure(bg=BORDER_IN)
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
                self.lbl_vram_pct.configure(text=f"{pct:.1f}%", fg=BAD if pct >= 92 else (WARN if pct >= 85 else TEXT))
                cw = max(self.vram_canvas.winfo_width(), 296)
                ollama_vram = sum(int(m.get("size_vram_bytes") or 0) for m in st.loaded_models)
                llm_vram = min(gpu_snap.vram_used, ollama_vram)
                llm_w = int((llm_vram / gpu_snap.vram_total) * cw)
                tot_w = int((pct / 100.0) * cw)
                gap = 2 if (llm_w > 1 and tot_w - llm_w > 1) else 0
                self.vram_canvas.coords(self.vram_rect_llm, 0, 1, llm_w, 8)
                self.vram_canvas.coords(self.vram_rect_other, min(tot_w, llm_w + gap), 1, tot_w, 8)
                self.spark_pts.append(pct)
                self.lbl_spark.configure(text=render_sparkline(list(self.spark_pts)))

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

            dot_col = BAD if (alert.level == "crit" or st.run_state == "error") else (WARN if (alert.level == "warn" or st.run_state == "running") else OK)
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
            self.root.destroy()

        def run(self) -> int:
            self.root.mainloop()
            return 0

    return VramfitTkHud().run()
