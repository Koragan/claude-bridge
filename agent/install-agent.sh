#!/usr/bin/env bash
# Installs the native host-side executor: a dedicated system user, a
# scoped sudoers rule (the ONLY sudo access this user ever gets), and a
# systemd service that polls the same shared data directory the 'brain'
# Docker container writes to.
#
# Usage:
#   sudo ./install-agent.sh /absolute/path/to/claude-bridge/data
#
# That path must be the SAME directory docker-compose.yml bind-mounts to
# /data in the brain container (the `./data` bind mount, resolved to an
# absolute path).
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "run this as root (sudo ./install-agent.sh <data-dir>)" >&2
  exit 1
fi

DATA_DIR="${1:-}"
if [ -z "$DATA_DIR" ]; then
  echo "usage: sudo ./install-agent.sh /absolute/path/to/claude-bridge/data" >&2
  exit 1
fi
DATA_DIR="$(realpath "$DATA_DIR")"

AGENT_USER="claude-bridge-agent"
INSTALL_DIR="/opt/claude-bridge-agent"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "== creating system user $AGENT_USER =="
if ! id "$AGENT_USER" &>/dev/null; then
  useradd --system --create-home --home-dir "/home/$AGENT_USER" --shell /usr/sbin/nologin "$AGENT_USER"
fi

echo "== installing agent code to $INSTALL_DIR (root-owned -- $AGENT_USER can run it, not modify it) =="
mkdir -p "$INSTALL_DIR"
cp "$SCRIPT_DIR"/executor.py "$SCRIPT_DIR"/sudo_runner.py "$SCRIPT_DIR"/protocol.py "$SCRIPT_DIR"/bridge_queue.py "$INSTALL_DIR/"
chown -R root:root "$INSTALL_DIR"
chmod 755 "$INSTALL_DIR"
chmod 644 "$INSTALL_DIR"/*.py
chmod 755 "$INSTALL_DIR/sudo_runner.py"

echo "== scoped sudoers rule (only sudo_runner.py, nothing else, ever) =="
SUDOERS_FILE="/etc/sudoers.d/claude-bridge-agent"
echo "$AGENT_USER ALL=(root) NOPASSWD: /usr/bin/python3 $INSTALL_DIR/sudo_runner.py *" > "$SUDOERS_FILE"
chmod 440 "$SUDOERS_FILE"
visudo -cf "$SUDOERS_FILE"

echo "== shared data directory permissions =="
mkdir -p "$DATA_DIR"
# The brain container and this host-native process are different users
# (likely different UIDs entirely) sharing one bind-mounted directory --
# world-writable is the pragmatic default for a single-host homelab setup.
# If you want tighter permissions, put both under a shared group instead
# and adjust this to 770 + chgrp.
chmod 777 "$DATA_DIR"

echo "== systemd service =="
cat > /etc/systemd/system/claude-bridge-agent.service <<EOF
[Unit]
Description=claude-bridge native host agent (executor)
After=network.target

[Service]
Type=simple
User=$AGENT_USER
Group=$AGENT_USER
Environment=CLAUDE_BRIDGE_DB_PATH=$DATA_DIR/queue.db
Environment=CLAUDE_BRIDGE_AUDIT_LOG=$DATA_DIR/audit.log
Environment=CLAUDE_BRIDGE_HEARTBEAT_PATH=$DATA_DIR/agent_heartbeat
Environment=CLAUDE_BRIDGE_SUDO_RUNNER=$INSTALL_DIR/sudo_runner.py
Environment=CLAUDE_BRIDGE_AGENT_PYTHON=/usr/bin/python3
# Uncomment to allow the 'exec' tier to launch GUI apps on a real desktop
# session (also run: xhost +SI:localuser:$AGENT_USER  as the desktop user
# first, every login -- see README).
# Environment=CLAUDE_BRIDGE_DISPLAY=:0
ExecStart=/usr/bin/python3 $INSTALL_DIR/executor.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now claude-bridge-agent

echo
echo "done. claude-bridge-agent is running and enabled at boot."
echo "check status:  systemctl status claude-bridge-agent"
echo "check logs:    journalctl -u claude-bridge-agent -f"
