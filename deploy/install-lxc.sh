#!/usr/bin/env bash
# Install or update MeshAuth on Debian 12/13 (e.g. a Proxmox LXC) as a systemd service.
#
#   bash install-lxc.sh            first install: asks for the companion's IP and a GitHub token
#   bash install-lxc.sh            again later: updates to the latest code and restarts
#
# Settings can also be given as environment variables, so it runs without questions:
#   GITHUB_TOKEN=...  MESH_HOST=192.168.1.60  bash install-lxc.sh
#
# Other variables:
#   MESHAUTH_REPO    git URL (default: the private GitHub repo)
#   MESHAUTH_BRANCH  branch to install (default: main)
#   MESH_PORT        companion TCP port (default: 5000)
#   WEB_PORT         web interface port (default: 8080)
#
# Layout:
#   /opt/meshauth                code + .venv (owned by root)
#   /etc/meshauth/meshauth.env   settings – edit, then: systemctl restart meshauth
#   /var/lib/meshauth            admins.csv, path_cache.json, control socket (owned by meshauth)
#   /usr/local/bin/meshauth      CLI: meshauth status | ask <key> | check-now | listen | paths
set -euo pipefail

REPO="${MESHAUTH_REPO:-https://github.com/Fywqdk/MeshAuth.git}"
BRANCH="${MESHAUTH_BRANCH:-main}"
APP=/opt/meshauth
ETC=/etc/meshauth
ENVFILE=$ETC/meshauth.env
DATA=/var/lib/meshauth
USER_NAME=meshauth

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root"
[ -r /etc/debian_version ] || die "this script is for Debian"

# --- packages ---------------------------------------------------------------
say "Installing packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git python3 python3-venv ca-certificates tzdata >/dev/null

# --- user and folders -------------------------------------------------------
if ! id "$USER_NAME" >/dev/null 2>&1; then
    say "Creating system user $USER_NAME"
    useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin "$USER_NAME"
fi
install -d -m 755 "$ETC"
install -d -m 750 -o "$USER_NAME" -g "$USER_NAME" "$DATA"

# --- code -------------------------------------------------------------------
# The token is only passed on the command line for this run; it is never
# written to disk (not in .git/config, not in the env file).
git_auth=()
if [[ "$REPO" == https://github.com/* ]]; then
    if [ -z "${GITHUB_TOKEN:-}" ] && [ -t 0 ]; then
        echo "The repo is private. Paste a GitHub token with read access to it"
        echo "(fine-grained token, repository access: MeshAuth, permission: Contents read-only)."
        read -r -s -p "GitHub token (empty = try without): " GITHUB_TOKEN; echo
    fi
    if [ -n "${GITHUB_TOKEN:-}" ]; then
        basic=$(printf 'x-access-token:%s' "$GITHUB_TOKEN" | base64 -w0)
        git_auth=(-c "http.extraHeader=Authorization: Basic $basic")
    fi
fi

if [ -d "$APP/.git" ]; then
    say "Updating code in $APP"
    git "${git_auth[@]}" -C "$APP" fetch -q origin "$BRANCH"
    git -C "$APP" checkout -q -B "$BRANCH" FETCH_HEAD
else
    say "Fetching code into $APP"
    git "${git_auth[@]}" clone -q --branch "$BRANCH" "$REPO" "$APP" \
        || die "git clone failed – check the token / URL"
fi
git config --global --add safe.directory "$APP" 2>/dev/null || true

say "Installing Python packages"
[ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

# --- settings ---------------------------------------------------------------
set_env() {  # set_env KEY VALUE – replace or append a line in the env file
    if grep -q "^$1=" "$ENVFILE"; then
        sed -i "s|^$1=.*|$1=$2|" "$ENVFILE"
    else
        echo "$1=$2" >>"$ENVFILE"
    fi
}

if [ ! -f "$ENVFILE" ]; then
    say "Creating $ENVFILE"
    if [ -z "${MESH_HOST:-}" ] && [ -t 0 ]; then
        read -r -p "IP address of the companion node: " MESH_HOST
    fi
    install -m 640 -g "$USER_NAME" "$APP/.env.example" "$ENVFILE"
    set_env MESH_CONNECTION tcp
    set_env MESH_HOST "${MESH_HOST:-192.168.1.60}"
    set_env MESH_PORT "${MESH_PORT:-5000}"
    set_env WEB_PORT "${WEB_PORT:-8080}"
    set_env ADMINS_CSV "$DATA/admins.csv"
    set_env PATH_CACHE "$DATA/path_cache.json"
    [ -n "${MESH_HOST:-}" ] || echo "   !! No companion IP given – set MESH_HOST in $ENVFILE"
else
    say "Keeping existing $ENVFILE"
fi

if [ ! -f "$DATA/admins.csv" ]; then
    say "Creating an empty $DATA/admins.csv"
    echo "public_key,admin_code,verified" >"$DATA/admins.csv"
    chown "$USER_NAME:$USER_NAME" "$DATA/admins.csv"
fi

# --- CLI wrapper ------------------------------------------------------------
cat >/usr/local/bin/meshauth <<EOF
#!/bin/sh
# Runs a MeshAuth command with the service's settings, as the service user.
set -a; . $ENVFILE; set +a
cd $APP
exec runuser -u $USER_NAME -- $APP/.venv/bin/python -m meshauth "\$@"
EOF
chmod 755 /usr/local/bin/meshauth

# --- systemd ----------------------------------------------------------------
cat >/etc/systemd/system/meshauth.service <<EOF
[Unit]
Description=MeshAuth - verify MeshCore repeater owners via owner info
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
Group=$USER_NAME
WorkingDirectory=$APP
EnvironmentFile=$ENVFILE
ExecStart=$APP/.venv/bin/python -m meshauth run
Restart=always
RestartSec=10
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF

if [ -d /run/systemd/system ]; then
    say "Starting the service"
    systemctl daemon-reload
    systemctl enable -q meshauth
    systemctl restart meshauth
    sleep 3
    systemctl --no-pager --lines=8 status meshauth || true
else
    echo "   !! systemd is not running here – start it by hand: $APP/.venv/bin/python -m meshauth run"
fi

ip=$(hostname -I 2>/dev/null | awk '{print $1}')
port=$(grep -E '^WEB_PORT=' "$ENVFILE" | cut -d= -f2)
cat <<EOF

MeshAuth is installed ($(git -C "$APP" log -1 --format='%h %s')).

  Web interface:  http://${ip:-<this machine>}:${port:-8080}/
  Settings:       $ENVFILE   (then: systemctl restart meshauth)
  Admin list:     $DATA/admins.csv
  Log:            journalctl -u meshauth -f
  Commands:       meshauth status | meshauth check-now | meshauth listen 10
  Update:         run this script again

Remember: the companion node takes one client at a time – nothing else may be connected to it.
The web page has no login – keep it on your own network.
EOF
