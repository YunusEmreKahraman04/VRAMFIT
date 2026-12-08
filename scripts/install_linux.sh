#!/usr/bin/env bash
set -euo pipefail

# Portable Linux user-space installer for vramfit (works on Arch, Fedora, Ubuntu, etc.)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${HOME}/.local/share/vramfit-app"
BIN_DIR="${HOME}/.local/bin"

mkdir -p "${INSTALL_DIR}" "${BIN_DIR}"
rm -rf "${INSTALL_DIR}/vramfit" "${INSTALL_DIR}/assets"
cp -r "${SCRIPT_DIR}/vramfit" "${INSTALL_DIR}/vramfit"
cp -r "${SCRIPT_DIR}/assets" "${INSTALL_DIR}/assets"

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
echo "     App menu launcher installed (~/.local/share/applications/vramfit.desktop)"
echo "     Make sure ${BIN_DIR} is in your PATH, then run: vramfit --probe"
