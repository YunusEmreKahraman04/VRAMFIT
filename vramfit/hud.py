"""Desktop HUD launcher: auto-selects GTK3 on Linux or Tkinter on Windows/macOS."""

from __future__ import annotations

import argparse
import platform
import sys

from .hud_common import install_desktop_entry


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

    return run_tk_hud(endpoint_url=args.url, gpu_selector=args.gpu, force_theme=args.theme)


if __name__ == "__main__":
    raise SystemExit(main())
