#!/usr/bin/env bash
set -euo pipefail

# Portable Linux user-space installer for vramfit (works on Ubuntu, Debian, Arch, Fedora, openSUSE)
# Flags:
#   --install-deps   Install missing GUI/notification packages via official distro package manager
#   --uninstall      Remove installed vramfit files and desktop entry

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="${SCRIPT_DIR}"
if [ ! -f "${REPO_DIR}/vramfit/__init__.py" ] && [ -f "${SCRIPT_DIR}/../vramfit/__init__.py" ]; then
    REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
fi

INSTALL_DIR="${HOME}/.local/share/vramfit-app"
BIN_DIR="${HOME}/.local/bin"
DESKTOP_FILE="${HOME}/.local/share/applications/vramfit.desktop"
INSTALL_DEPS=0
UNINSTALL=0

for arg in "$@"; do
    case "$arg" in
        --install-deps) INSTALL_DEPS=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help)
            echo "Usage: $0 [--install-deps] [--uninstall]"
            exit 0
            ;;
        *)
            echo "[ERROR] Unknown argument: $arg" >&2
            exit 2
            ;;
    esac
done

if [ "${UNINSTALL}" -eq 1 ]; then
    rm -rf "${INSTALL_DIR}" "${BIN_DIR}/vramfit" "${BIN_DIR}/vramfit-hud" "${DESKTOP_FILE}"
    echo "[OK] Uninstalled vramfit from ${INSTALL_DIR} and ${BIN_DIR}"
    exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "[ERROR] python3 (>= 3.10) is required." >&2
    exit 1
fi

python3 -c "import sys; assert sys.version_info >= (3, 10)" 2>/dev/null || {
    echo "[ERROR] Python 3.10+ is required (found $(python3 --version 2>&1))." >&2
    exit 1
}

has_gui_toolkit() {
    python3 -c "import gi; gi.require_version('Gtk', '3.0')" 2>/dev/null \
        || python3 -c "import tkinter" 2>/dev/null
}

if ! has_gui_toolkit; then
    echo "[WARN] Neither GTK3 (python3-gi) nor Tkinter (python3-tk) was found for the Desktop HUD."
    if [ "${INSTALL_DEPS}" -eq 1 ]; then
        if command -v apt-get >/dev/null 2>&1; then
            echo "[INFO] Installing official Debian/Ubuntu HUD packages via apt-get..."
            sudo apt-get update && sudo apt-get install -y python3-gi gir1.2-gtk-3.0 libnotify-bin
        elif command -v dnf >/dev/null 2>&1; then
            echo "[INFO] Installing official Fedora HUD packages via dnf..."
            sudo dnf install -y python3-gobject gtk3 libnotify
        elif command -v pacman >/dev/null 2>&1; then
            echo "[INFO] Installing official Arch HUD packages via pacman..."
            sudo pacman -S --needed --noconfirm python-gobject gtk3 libnotify
        elif command -v zypper >/dev/null 2>&1; then
            echo "[INFO] Installing official openSUSE HUD packages via zypper..."
            sudo zypper --non-interactive install python3-gobject gtk3 libnotify-tools
        else
            echo "[WARN] Unsupported package manager; install GTK3 (PyGObject) or python3-tk manually."
        fi
    else
        echo "       Re-run with --install-deps to install official distro GUI packages automatically."
    fi
fi

mkdir -p "${INSTALL_DIR}" "${BIN_DIR}"
rm -rf "${INSTALL_DIR}/vramfit" "${INSTALL_DIR}/assets"
cp -r "${REPO_DIR}/vramfit" "${INSTALL_DIR}/vramfit"
cp -r "${REPO_DIR}/assets" "${INSTALL_DIR}/assets"

cat > "${BIN_DIR}/vramfit" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="${INSTALL_DIR}\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m vramfit.cli "\$@"
EOF
chmod +x "${BIN_DIR}/vramfit"

cat > "${BIN_DIR}/vramfit-hud" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="${INSTALL_DIR}\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m vramfit.hud "\$@"
EOF
chmod +x "${BIN_DIR}/vramfit-hud"

PYTHONPATH="${INSTALL_DIR}" python3 -m vramfit.hud --install-desktop

echo ""
echo "[OK] Installed vramfit & vramfit-hud into ${BIN_DIR}"
echo "     App menu launcher installed (${DESKTOP_FILE})"
echo "     Make sure ${BIN_DIR} is in your PATH, then run: vramfit --probe"
