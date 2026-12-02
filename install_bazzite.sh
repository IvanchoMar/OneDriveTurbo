#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
APP_SHARE="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"

mkdir -p "$BIN_DIR" "$APP_SHARE" "$ICON_DIR"

PYTHON_BIN="python3"
if ! python3 -c "import PySide6" 2>/dev/null && ! python3 -c "import PyQt6" 2>/dev/null; then
  echo "PySide6/PyQt6 no detectado en el sistema; creando entorno virtual..."
  python3 -m venv "${APP_DIR}/.venv"
  "${APP_DIR}/.venv/bin/pip" install --upgrade pip
  "${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt"
  PYTHON_BIN="${APP_DIR}/.venv/bin/python"
fi

if ! command -v aria2c >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    echo "Instalando aria2 mediante Homebrew (opcional para máxima velocidad)..."
    brew install aria2 || true
  else
    echo "Aviso: aria2c no instalado; se usará el motor nativo Python multihilo."
  fi
fi

cat > "${BIN_DIR}/onedrive-turbo" <<EOF
#!/usr/bin/env bash
export PATH="\${HOME}/.local/bin:/home/linuxbrew/.linuxbrew/bin:\${PATH}"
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
echo "Instalación completada en Bazzite. Ejecuta: onedrive-turbo"
