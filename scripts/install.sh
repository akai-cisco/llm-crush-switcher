#!/bin/bash
# Install llm-crush-switcher as a systemd service.
#   ./scripts/install.sh                 control server only
#   ./scripts/install.sh --gpu-limits    also install the AMD GPU power-cap service
# Run as the user that owns llama.cpp / Crush (it asks for sudo itself).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME="$(id -un)"
PYTHON="$(command -v python3)"
GPU=0
[ "${1:-}" = "--gpu-limits" ] && GPU=1

[ -f "$ROOT/config.toml" ] || { echo "config.toml missing: cp config.example.toml config.toml"; exit 1; }
[ -f "$ROOT/models.toml" ] || { echo "models.toml missing: cp models.example.toml models.toml"; exit 1; }
"$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' \
  || { echo "Python 3.11+ is required (tomllib)"; exit 1; }
command -v tmux >/dev/null || { echo "tmux is not installed"; exit 1; }

sed -e "s|@USER@|$USER_NAME|g" -e "s|@INSTALL_DIR@|$ROOT|g" -e "s|@PYTHON@|$PYTHON|g" \
  "$ROOT/systemd/llm-crush-switcher.service.in" | sudo tee /etc/systemd/system/llm-crush-switcher.service >/dev/null

if [ "$GPU" = 1 ]; then
  # root helper that sets ONE GPU's power cap (used by the thermal power throttle)
  sudo install -m 0755 "$ROOT/scripts/gpu-cap.sh" /usr/local/sbin/gpu-cap.sh
  SUDOERS_TMP="$(mktemp)"
  echo "$USER_NAME ALL=(root) NOPASSWD: /usr/local/sbin/gpu-cap.sh" > "$SUDOERS_TMP"
  if sudo visudo -cf "$SUDOERS_TMP" >/dev/null; then
    sudo install -m 0440 "$SUDOERS_TMP" /etc/sudoers.d/llm-switcher-gpu-cap
  else
    echo "sudoers entry failed validation; not installed" >&2
  fi
  rm -f "$SUDOERS_TMP"

  sudo install -m 0755 "$ROOT/scripts/gpu-limits.sh" /usr/local/sbin/gpu-limits.sh
  sudo install -m 0644 "$ROOT/systemd/gpu-limits.service" /etc/systemd/system/gpu-limits.service
  sudo mkdir -p /etc/llm-switcher
  if [ ! -f /etc/llm-switcher/gpu-limits.conf ]; then
    echo '# GPU_CAPS="0000:17:00.0=55 0000:65:00.0=85"   # <PCI address>=<watts>, see `lspci`' \
      | sudo tee /etc/llm-switcher/gpu-limits.conf >/dev/null
    echo "Edit /etc/llm-switcher/gpu-limits.conf, then: sudo systemctl restart gpu-limits"
  fi
  sudo systemctl daemon-reload
  sudo systemctl enable --now gpu-limits.service
fi

sudo systemctl daemon-reload
sudo systemctl enable --now llm-crush-switcher.service
echo "Done. Status: systemctl status llm-crush-switcher   Logs: journalctl -u llm-crush-switcher -f"
