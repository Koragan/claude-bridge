#!/usr/bin/env bash
# One-time setup: generates all secrets into ./data (idempotent -- safe to
# re-run, it never overwrites anything that already exists), then creates
# the ntfy admin account the brain container will authenticate with.
#
# Run this once, before `docker compose up`.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
DATA_DIR="$(pwd)/data"
mkdir -p "$DATA_DIR/ntfy"

rand() { openssl rand -hex "$1"; }
rand_b32() { openssl rand 20 | base32 | tr -d '=\n'; }

# --- OAuth config (JWT signing secret + your login password) --------------
if [ ! -f "$DATA_DIR/oauth_config.json" ]; then
  JWT_SECRET="$(rand 32)"
  LOGIN_PASSWORD="$(rand 16)"
  cat > "$DATA_DIR/oauth_config.json" <<EOF
{"jwt_secret": "$JWT_SECRET", "login_password": "$LOGIN_PASSWORD"}
EOF
  echo "generated OAuth login password (you'll need this once, to authorize claude.ai's connector):"
  echo "  $LOGIN_PASSWORD"
else
  echo "oauth_config.json already exists, leaving it alone"
fi

# --- TOTP secret (exec_sudo second factor) ---------------------------------
if [ ! -f "$DATA_DIR/totp_secret.json" ]; then
  TOTP_SECRET="$(rand_b32)"
  cat > "$DATA_DIR/totp_secret.json" <<EOF
{"totp_secret": "$TOTP_SECRET"}
EOF
  echo
  echo "generated TOTP secret for the exec_sudo second factor. Add it to an"
  echo "authenticator app (Google Authenticator, Aegis, 1Password, etc.) via"
  echo "manual entry, using this otpauth:// URI:"
  echo
  echo "  otpauth://totp/claude-bridge?secret=$TOTP_SECRET&issuer=claude-bridge"
  echo
else
  echo "totp_secret.json already exists, leaving it alone"
fi

# --- ntfy credentials + topics ---------------------------------------------
if [ ! -f "$DATA_DIR/ntfy_creds.json" ]; then
  NTFY_USER="admin"
  NTFY_PASSWORD="$(rand 12)"
  TOPIC_SUFFIX="$(rand 8)"
  cat > "$DATA_DIR/ntfy_creds.json" <<EOF
{
  "base_url": "http://ntfy",
  "notify_topic": "bridge-$TOPIC_SUFFIX",
  "control_topic": "bridge-$TOPIC_SUFFIX-control",
  "username": "$NTFY_USER",
  "password": "$NTFY_PASSWORD"
}
EOF
  echo
  echo "generated ntfy credentials -- these are used internally between the"
  echo "brain container and the bundled ntfy service. If you're exposing ntfy"
  echo "publicly (e.g. via a tunnel, so your phone can reach it), subscribe"
  echo "to the notify topic in the ntfy app using these same credentials:"
  echo "  user: $NTFY_USER"
  echo "  topic: bridge-$TOPIC_SUFFIX"
  echo
else
  echo "ntfy_creds.json already exists, leaving it alone"
fi

echo "== starting ntfy so we can create its admin account =="
docker compose up -d ntfy
echo "waiting for ntfy to be healthy..."
until curl -s -o /dev/null http://127.0.0.1:8091/v1/health; do
  sleep 1
done

NTFY_USER="$(python3 -c "import json; print(json.load(open('$DATA_DIR/ntfy_creds.json'))['username'])" 2>/dev/null || echo admin)"
NTFY_PASSWORD="$(python3 -c "import json; print(json.load(open('$DATA_DIR/ntfy_creds.json'))['password'])" 2>/dev/null)"
if ! docker compose exec ntfy ntfy user list 2>/dev/null | grep -q "^user $NTFY_USER "; then
  echo "== creating ntfy admin user =="
  docker compose exec ntfy ntfy user add --role=admin "$NTFY_USER" <<EOF
$NTFY_PASSWORD
$NTFY_PASSWORD
EOF
else
  echo "ntfy user '$NTFY_USER' already exists, leaving it alone"
fi

echo
echo "setup complete. Next: docker compose up -d"
echo "then: sudo ./agent/install-agent.sh $DATA_DIR"
