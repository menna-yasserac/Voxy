#!/usr/bin/env bash
set -euo pipefail

# Expected layout:
# ~/OS/
#   app.py
#   .venv/bin/python
#   audio_service_AI.py
#   command_understanding.py
#   execution.py
#   system integration/assets/...
#   voxy_v2/install.sh

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
VENV_PYTHON="$PROJECT_DIR/.venv/bin/python"
APP_FILE="$PROJECT_DIR/app.py"
ASSET_DIR="$PROJECT_DIR/system integration/assets"
ICON_FILE="$ASSET_DIR/voxy_icon.png"

required_files=(
  "$APP_FILE"
  "$VENV_PYTHON"
  "$PROJECT_DIR/audio_service_AI.py"
  "$PROJECT_DIR/command_understanding.py"
  "$PROJECT_DIR/execution.py"
  "$ASSET_DIR/voxy_icon.png"
  "$ASSET_DIR/voxy_logo_mark.png"
)

for file in "${required_files[@]}"; do
  if [[ ! -f "$file" ]]; then
    echo "ERROR: Required file not found: $file" >&2
    exit 1
  fi
done

# Apply only the known asset-path correction in app.py.
python3 "$SCRIPT_DIR/patch.py" "$APP_FILE"

mkdir -p "$HOME/.local/share/applications" "$HOME/.config/voxy"

# Launcher wrapper sources the optional API-key file if the user creates it later.
cat > "$SCRIPT_DIR/launch_voxy.sh" <<'LAUNCHER'
#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="$HOME/.config/voxy/voxy.env"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

cd "$PROJECT_DIR"
exec "$PROJECT_DIR/.venv/bin/python" "$PROJECT_DIR/app.py"
LAUNCHER

chmod 700 "$SCRIPT_DIR/launch_voxy.sh"

cat > "$HOME/.local/share/applications/voxy.desktop" <<DESKTOP
[Desktop Entry]
Version=1.0
Type=Application
Name=Voxy
Comment=Voxy voice assistant
Exec=$SCRIPT_DIR/launch_voxy.sh
Icon=$ICON_FILE
Terminal=false
Categories=Utility;Accessibility;
StartupNotify=true
DESKTOP

chmod 644 "$HOME/.local/share/applications/voxy.desktop"

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$HOME/.local/share/applications" >/dev/null 2>&1 || true
fi

echo
echo "Voxy launcher installed successfully."
echo "Application: $APP_FILE"
echo "Python:      $VENV_PYTHON"
echo "Assets:      $ASSET_DIR"
echo
echo "The API key has NOT been added yet."
echo "When ready, create: $HOME/.config/voxy/voxy.env"
echo 'Add this line there: GROQ_API_KEY="YOUR_KEY_HERE"'
echo "Then protect it with: chmod 600 ~/.config/voxy/voxy.env"
echo
echo "Search for Voxy in the Ubuntu applications menu."

