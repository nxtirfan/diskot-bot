#!/usr/bin/env bash
set -euo pipefail

# Helper setup untuk AWS EC2 (Ubuntu 22.04/24.04 atau Amazon Linux 2023)
APP_DIR="/opt/diskot-bot"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> Mendeteksi package manager..."
if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update -y
  sudo apt-get install -y python3 python3-venv python3-pip libffi-dev libnacl-dev
  SERVICE_USER="${SUDO_USER:-ubuntu}"
elif command -v dnf >/dev/null 2>&1; then
  sudo dnf install -y python3 python3-pip libffi-devel libsodium-devel
  SERVICE_USER="${SUDO_USER:-ec2-user}"
else
  echo "Package manager tidak dikenali. Install python3, python3-venv, dan libffi secara manual." >&2
  exit 1
fi

echo "==> Menyalin file ke ${APP_DIR}..."
sudo mkdir -p "${APP_DIR}"
sudo cp -r "${SCRIPT_DIR}/bot.py" "${SCRIPT_DIR}/config.py" "${SCRIPT_DIR}/cogs" "${SCRIPT_DIR}/requirements.txt" "${SCRIPT_DIR}/.env.example" "${APP_DIR}/"
sudo chown -R "${SERVICE_USER}:${SERVICE_USER}" "${APP_DIR}"

echo "==> Membuat virtual environment & menginstall dependency..."
sudo -u "${SERVICE_USER}" python3 -m venv "${APP_DIR}/.venv"
sudo -u "${SERVICE_USER}" "${APP_DIR}/.venv/bin/pip" install --upgrade pip
sudo -u "${SERVICE_USER}" "${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt"

if [ ! -f "${APP_DIR}/.env" ]; then
  sudo -u "${SERVICE_USER}" cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  sudo chmod 600 "${APP_DIR}/.env"
  echo "!! File ${APP_DIR}/.env dibuat. Isi DISCORD_TOKEN dan VOICE_CHANNEL_ID sebelum menyalakan service."
fi

echo "==> Memasang systemd service..."
sed "s/^User=.*/User=${SERVICE_USER}/" "${SCRIPT_DIR}/deploy/diskot-bot.service" | sudo tee /etc/systemd/system/diskot-bot.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable diskot-bot.service

echo ""
echo "Selesai! Langkah berikutnya:"
echo "  1. Edit token & channel ID:  sudo nano ${APP_DIR}/.env"
echo "  2. Nyalakan bot:             sudo systemctl start diskot-bot"
echo "  3. Cek log live:             sudo journalctl -u diskot-bot -f"
