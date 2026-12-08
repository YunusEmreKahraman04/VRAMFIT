#!/usr/bin/env python3
"""Build a clean Debian/Ubuntu .deb package for vramfit (zero external dependencies)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from vramfit import __version__  # noqa: E402


def build_deb(out_dir: Path, version: str = __version__) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    deb_path = out_dir / f"vramfit_{version}_all.deb"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / f"vramfit_{version}_all"
        debian_dir = root / "DEBIAN"
        pkg_dir = root / "usr" / "lib" / "python3" / "dist-packages" / "vramfit"
        bin_dir = root / "usr" / "bin"
        apps_dir = root / "usr" / "share" / "applications"
        icon_dir = root / "usr" / "share" / "icons" / "hicolor" / "scalable" / "apps"
        assets_dir = root / "usr" / "share" / "vramfit" / "assets"

        for d in (root, debian_dir, pkg_dir, bin_dir, apps_dir, icon_dir, assets_dir):
            d.mkdir(parents=True, exist_ok=True)
        for p in [root, *root.rglob("*")]:
            if p.is_dir():
                p.chmod(0o755)

        # Copy vramfit Python package
        for pyf in (REPO_ROOT / "vramfit").glob("*.py"):
            shutil.copy2(pyf, pkg_dir / pyf.name)

        # Copy icons & assets
        for src, dst in (
            (REPO_ROOT / "assets" / "logo.svg", icon_dir / "vramfit.svg"),
            (REPO_ROOT / "assets" / "logo.png", assets_dir / "logo.png"),
            (REPO_ROOT / "assets" / "logo.svg", assets_dir / "logo.svg"),
        ):
            shutil.copy2(src, dst)
            dst.chmod(0o644)

        # Entrypoint wrappers
        cli_bin = bin_dir / "vramfit"
        cli_bin.write_text("#!/usr/bin/env python3\nimport sys\nfrom vramfit.cli import main\nraise SystemExit(main())\n", encoding="utf-8")
        cli_bin.chmod(0o755)

        hud_bin = bin_dir / "vramfit-hud"
        hud_bin.write_text("#!/usr/bin/env python3\nimport sys\nfrom vramfit.hud import main\nraise SystemExit(main())\n", encoding="utf-8")
        hud_bin.chmod(0o755)

        # Desktop launcher
        desktop = apps_dir / "vramfit.desktop"
        desktop.write_text(
            "\n".join(
                [
                    "[Desktop Entry]",
                    "Type=Application",
                    "Name=vramfit HUD",
                    "GenericName=Local LLM VRAM & Speed Profiler",
                    "Comment=Live local LLM VRAM, thermal, power & context profiling widget",
                    "Exec=/usr/bin/vramfit-hud",
                    "Icon=vramfit",
                    "Terminal=false",
                    "Categories=Development;System;Monitor;",
                    "Keywords=llm;vram;gpu;ollama;llama;benchmark;",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        desktop.chmod(0o644)

        # DEBIAN/control
        control = debian_dir / "control"
        control.write_text(
            "\n".join(
                [
                    "Package: vramfit",
                    f"Version: {version}",
                    "Section: utils",
                    "Priority: optional",
                    "Architecture: all",
                    "Depends: python3 (>= 3.10)",
                    "Recommends: python3-gi, gir1.2-gtk-3.0, libnotify-bin",
                    "Maintainer: Yunus Emre Kahraman <128974246+YunusEmreKahraman04@users.noreply.github.com>",
                    "Homepage: https://github.com/YunusEmreKahraman04/VRAMFIT",
                    "Description: Live VRAM, KV-Cache & Context Profiler + Desktop HUD for Local LLMs",
                    " Zero-dependency CLI profiler and Minimalist Pro floating desktop HUD for",
                    " local LLMs (Ollama, llama.cpp, LM Studio, vLLM) on AMD ROCm and NVIDIA.",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        control.chmod(0o644)

        subprocess.run(["dpkg-deb", "--root-owner-group", "--build", str(root), str(deb_path)], check=True)

    return deb_path


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else (REPO_ROOT / "dist")
    ver = sys.argv[2].lstrip("v") if len(sys.argv) > 2 else __version__
    built = build_deb(out, ver)
    print(f"[OK] Built {built}")
