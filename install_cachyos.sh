#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
APP_SHARE="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"

mkdir -p "$BIN_DIR" "$APP_SHARE" "$ICON_DIR"

echo "Instalando dependencias en CachyOS / Arch Linux..."
if command -v pacman >/dev/null 2>&1; then
  sudo pacman -S --needed --noconfirm python python-pyside6 aria2
fi

PYTHON_BIN="python3"
if ! python3 -c "import PySide6" 2>/dev/null && ! python3 -c "import PyQt6" 2>/dev/null; then
  python3 -m venv "${APP_DIR}/.venv"
  "${APP_DIR}/.venv/bin/pip" install --upgrade pip
  "${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt"
  PYTHON_BIN="${APP_DIR}/.venv/bin/python"
fi

cat > "${BIN_DIR}/onedrive-turbo" <<EOF
#!/usr/bin/env bash
exec "${PYTHON_BIN}" "${APP_DIR}/main.py" "\$@"
EOF
chmod +x "${BIN_DIR}/onedrive-turbo"

cp "${APP_DIR}/assets/onedrive-turbo.svg" "${ICON_DIR}/onedrive-turbo.svg"

cat > "${APP_SHARE}/onedrive-turbo.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=OneDrive Turbo Downloader
Comment=Descarga archivos de OneDrive a máxima velocidad
Exec=${BIN_DIR}/onedrive-turbo
Icon=onedrive-turbo
Terminal=false
Categories=Network;FileTransfer;
StartupNotify=true
EOF

update-desktop-database "$APP_SHARE" 2>/dev/null || true
echo "Instalación completada en CachyOS. Ejecuta: onedrive-turbo"
