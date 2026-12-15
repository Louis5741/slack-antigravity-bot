#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
WORKSPACE_DIR="${HOME}/workspace"
AGY_SETTINGS_DIR="${HOME}/.gemini/antigravity-cli"
AGY_SETTINGS_FILE="${AGY_SETTINGS_DIR}/settings.json"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"

echo "==> [1/6] Checking swap (recommended for GCP e2-micro 1GB RAM)..."
if [[ -z "$(swapon --show --noheadings)" ]]; then
  echo "Creating 2G /swapfile..."
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  if ! grep -q '^/swapfile ' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  fi
  sudo sysctl -w vm.swappiness=10 >/dev/null
  if ! grep -q '^vm.swappiness=' /etc/sysctl.conf; then
    echo 'vm.swappiness=10' | sudo tee -a /etc/sysctl.conf >/dev/null
  fi
else
  echo "Swap already active."
fi

echo "==> [2/6] Installing system packages and enabling unprivileged userns for sandbox..."
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git curl jq dbus-user-session
echo 'kernel.apparmor_restrict_unprivileged_userns=0' | sudo tee /etc/sysctl.d/99-agy-userns.conf >/dev/null
sudo sysctl --system >/dev/null || true

echo "==> [3/6] Installing Antigravity CLI (agy) if missing..."
export PATH="${HOME}/.local/bin:${PATH}"
if ! command -v agy >/dev/null 2>&1; then
  curl -fsSL https://antigravity.google/cli/install.sh | bash
  if ! grep -q 'HOME/.local/bin' "${HOME}/.bashrc" 2>/dev/null; then
    echo 'export PATH="$HOME/.local/bin:$PATH"' >> "${HOME}/.bashrc"
  fi
else
  echo "agy already installed: $(agy --version || true)"
fi

echo "==> [4/6] Preparing isolated workspace and trusting it in agy settings..."
mkdir -p "${WORKSPACE_DIR}"
mkdir -p "${AGY_SETTINGS_DIR}"
python3 - "${AGY_SETTINGS_FILE}" "${WORKSPACE_DIR}" <<'PY'
import json
import pathlib
import sys

settings_path = pathlib.Path(sys.argv[1])
workspace_path = str(pathlib.Path(sys.argv[2]).resolve())

data = {}
if settings_path.exists():
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}

trusted = data.get("trustedWorkspaces")
if not isinstance(trusted, list):
    trusted = []
if workspace_path not in trusted:
    trusted.append(workspace_path)
data["trustedWorkspaces"] = trusted
data.setdefault("agentMode", "auto")

settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
print(f"Updated {settings_path} (trustedWorkspaces includes {workspace_path})")
PY

echo "==> [5/6] Setting up Python virtualenv and installing slack-antigravity-bot..."
cd "${REPO_DIR}"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e .

echo "==> [6/6] Installing systemd --user service and enabling linger..."
mkdir -p "${SYSTEMD_USER_DIR}"
cp "${REPO_DIR}/deploy/slack-agy-bot.service" "${SYSTEMD_USER_DIR}/slack-agy-bot.service"
sudo loginctl enable-linger "${USER}" || true
systemctl --user daemon-reload || true

echo ""
echo "============================================================"
echo "Setup complete! Next steps:"
echo "1. Run 'agy' once over SSH to complete Remote SSH OAuth login:"
echo "     agy"
echo "2. Verify headless execution works:"
echo "     agy -p \"Reply with OK\" --output-format json --sandbox"
echo "3. Create your .env file:"
echo "     cp ${REPO_DIR}/.env.example ${REPO_DIR}/.env && nano ${REPO_DIR}/.env"
echo "4. Start the 24/7 background service:"
echo "     systemctl --user enable --now slack-agy-bot"
echo "5. Watch logs:"
echo "     journalctl --user -u slack-agy-bot -f"
echo "============================================================"
