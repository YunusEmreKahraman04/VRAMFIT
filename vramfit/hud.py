"""Desktop HUD launcher: auto-selects GTK3 on Linux or Tkinter on Windows/macOS."""

from __future__ import annotations

import argparse
import os
import platform
import sys
import traceback

from . import configure_stdio_utf8
from .hud_common import default_reports_dir, install_desktop_entry


def _ensure_std_streams() -> None:
    """Guard against sys.stdout/sys.stderr being None under PyInstaller --windowed on Windows."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    configure_stdio_utf8()


def _report_frozen_crash(exc: BaseException) -> None:
    """Persist startup/runtime traceback for --windowed builds where console stderr is hidden."""
    tb = traceback.format_exc()
    log_path = default_reports_dir().parent / "hud-crash.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(tb, encoding="utf-8")
    except OSError:
        pass
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "vramfit HUD Error",
            f"vramfit HUD failed to start:\n\n{exc}\n\nCrash log saved to:\n{log_path}",
        )
        root.destroy()
    except Exception:
        pass


def _has_gtk3() -> bool:
    try:
        import gi  # type: ignore[import-untyped]

        gi.require_version("Gtk", "3.0")
        return True
    except (ImportError, ValueError):
        return False


def _has_tk() -> bool:
    try:
        import tkinter  # noqa: F401

        return True
    except ImportError:
        return False


def main(argv: list[str] | None = None) -> int:
    _ensure_std_streams()
    p = argparse.ArgumentParser(
        prog="vramfit-hud",
        description="vramfit desktop sticky-note performance HUD (Linux GTK3 / Windows & macOS Tkinter).",
    )
    p.add_argument("--url", default="", help="Local LLM server URL (default: last used or http://127.0.0.1:11434)")
    p.add_argument("--gpu", default=None, help="Select specific GPU (default: highest-VRAM discrete GPU)")
    p.add_argument(
        "--backend",
        choices=["auto", "gtk", "tk"],
        default="auto",
        help="GUI toolkit backend (auto: GTK3 on Linux if installed, otherwise Tkinter).",
    )
    p.add_argument(
        "--install-desktop",
        action="store_true",
        help="Install Linux application menu entry (~/.local/share/applications/vramfit.desktop).",
    )
    p.add_argument("--screenshot", default=None, help="Capture HUD PNG screenshot and exit (GTK3).")
    p.add_argument("--record-gif", default=None, help="Record a short animated HUD GIF and exit (GTK3 + Pillow).")
    p.add_argument("--expanded", action="store_true", help="Start with the results drawer expanded.")
    p.add_argument("--pill", action="store_true", help="Start collapsed in Micro-Pill mode.")
    p.add_argument("--theme", choices=["dark", "light"], default=None, help="Override HUD theme (dark or light).")
    args = p.parse_args(argv)

    if args.install_desktop:
        path = install_desktop_entry(args.url or "http://127.0.0.1:11434")
        print(f"[OK] Desktop launcher installed: {path}")
        return 0

    backend = args.backend
    if backend == "auto":
        if platform.system() == "Linux" and _has_gtk3():
            backend = "gtk"
        elif _has_tk():
            backend = "tk"
        elif _has_gtk3():
            backend = "gtk"
        else:
            print("[ERROR] Neither GTK3 (python3-gi) nor Tkinter (python3-tk) is available.", file=sys.stderr)
            return 2

    try:
        if backend == "gtk":
            from .hud_gtk import run_gtk_hud

            return run_gtk_hud(
                endpoint_url=args.url,
                gpu_selector=args.gpu,
                screenshot_path=args.screenshot,
                record_gif_path=args.record_gif,
                force_expanded=args.expanded,
                force_pill=args.pill,
                force_theme=args.theme,
            )

        from .hud_tk import run_tk_hud

        return run_tk_hud(
            endpoint_url=args.url,
            gpu_selector=args.gpu,
            force_expanded=args.expanded,
            force_pill=args.pill,
            force_theme=args.theme,
        )
    except Exception as exc:
        if getattr(sys, "frozen", False):
            _report_frozen_crash(exc)
            return 1
        raise


if __name__ == "__main__":
    raise SystemExit(main())
