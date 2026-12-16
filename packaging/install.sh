#!/bin/sh
# Installs labkeeper from this clone, or upgrades it in place:
#
#   git clone https://github.com/joshnroy/labkeeper && cd labkeeper && sudo ./packaging/install.sh
#
# labkeeper gets its own Python environment in /opt/labkeeper/venv, separate
# from the system Python and any other Python on the machine. With uv
# (https://docs.astral.sh/uv/) it also gets its own Python 3.12, kept in
# /opt/labkeeper/python. Without uv it uses python3 -m venv.
#
# It also installs /usr/local/bin/labkeeper (a link into the environment) and
# the systemd unit, and makes /etc/labkeeper and /var/lib/labkeeper. Your
# config and secret in /etc/labkeeper are never touched. Run it again after
# a git pull to upgrade. packaging/uninstall.sh takes it all out again.
set -eu

PREFIX=/opt/labkeeper
VENV=/opt/labkeeper/venv
UNIT=/etc/systemd/system/labkeeper.service

cd "$(dirname "$0")/.."
if [ ! -f pyproject.toml ] || [ ! -f requirements.lock ] || [ ! -d src/labkeeper ]; then
  echo "install.sh: run it from a labkeeper clone (packaging/install.sh)" >&2
  exit 1
fi
if [ "$(id -u)" -ne 0 ]; then
  echo "install.sh: needs root: sudo ./packaging/install.sh" >&2
  exit 1
fi
if [ "$(uname -s)" != Linux ]; then
  echo "install.sh: the labkeeper agent runs on Linux only." >&2
  echo "On this machine, use a development environment instead: make dev" >&2
  exit 1
fi
if command -v dpkg-query >/dev/null 2>&1 &&
   dpkg-query -W -f='${Status}' labkeeper 2>/dev/null | grep -q 'install ok installed'; then
  echo "install.sh: the old labkeeper .deb is installed. Remove it first; your" >&2
  echo "config and secret in /etc/labkeeper stay:  sudo apt remove labkeeper" >&2
  exit 1
fi

# --- find uv -------------------------------------------------------------------
# sudo resets PATH, so also look where uv's installer puts it for the user
# who ran sudo.
UV=$(command -v uv 2>/dev/null || true)
if [ -z "$UV" ] && [ -n "${SUDO_USER:-}" ] && command -v getent >/dev/null 2>&1; then
  USER_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6)
  for c in "$USER_HOME/.local/bin/uv" "$USER_HOME/.cargo/bin/uv"; do
    if [ -x "$c" ]; then UV=$c; break; fi
  done
fi
if [ -z "$UV" ]; then
  for c in /root/.local/bin/uv /root/.cargo/bin/uv /usr/local/bin/uv; do
    if [ -x "$c" ]; then UV=$c; break; fi
  done
fi

mkdir -p "$PREFIX"
chmod 755 "$PREFIX"

# An environment that no longer runs (say, its Python was removed) is made again.
if [ -e "$VENV" ] && ! "$VENV/bin/python" -c 'import sys; assert sys.version_info >= (3, 10)' >/dev/null 2>&1; then
  echo "The environment in $VENV doesn't run; making it again."
  rm -rf /opt/labkeeper/venv
fi

# --- the environment -----------------------------------------------------------
if [ -n "$UV" ]; then
  echo "Using uv ($UV)."
  # Keep uv's Python and cache under /opt/labkeeper, so the environment
  # doesn't depend on anything in a home directory.
  UV_PYTHON_INSTALL_DIR=$PREFIX/python
  UV_CACHE_DIR=$PREFIX/uv-cache
  export UV_PYTHON_INSTALL_DIR UV_CACHE_DIR
  if [ ! -x "$VENV/bin/python" ]; then
    "$UV" venv --python 3.12 --python-preference only-managed "$VENV"
  fi
  "$UV" pip install --python "$VENV/bin/python" --reinstall-package labkeeper -r requirements.lock .
else
  echo "uv not found; using python3 -m venv."
  if ! command -v python3 >/dev/null 2>&1; then
    echo "install.sh: python3 is not installed: sudo apt install python3 python3-venv" >&2
    exit 1
  fi
  if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "install.sh: labkeeper needs Python 3.10 or newer; this python3 is $(python3 -V 2>&1)." >&2
    echo "Install uv (https://docs.astral.sh/uv/) and run this again: it brings its own Python." >&2
    exit 1
  fi
  if [ ! -x "$VENV/bin/python" ]; then
    if ! python3 -m venv "$VENV"; then
      rm -rf /opt/labkeeper/venv
      echo "install.sh: python3 -m venv failed. On Debian or Ubuntu: sudo apt install python3-venv" >&2
      exit 1
    fi
  fi
  PIP_DISABLE_PIP_VERSION_CHECK=1
  export PIP_DISABLE_PIP_VERSION_CHECK
  "$VENV/bin/python" -m pip install -q -r requirements.lock
  "$VENV/bin/python" -m pip install -q --force-reinstall --no-deps .
fi

# --- command, service and directories -------------------------------------------
ln -sfn "$VENV/bin/labkeeper" /usr/local/bin/labkeeper
install -m 644 packaging/labkeeper.service "$UNIT"
mkdir -p /etc/labkeeper /var/lib/labkeeper
chmod 700 /etc/labkeeper
mkdir -p /usr/share/labkeeper
install -m 644 packaging/config.example.yaml README.md /usr/share/labkeeper/

echo "Installed $("$VENV/bin/labkeeper" version) in $VENV"
if ! command -v ethtool >/dev/null 2>&1; then
  echo "Note: ethtool is not installed. labkeeper needs it for Wake-on-LAN: sudo apt install ethtool"
fi
if ! command -v ping >/dev/null 2>&1; then
  echo "Note: ping is not installed. labkeeper uses it to tell frozen machines from off ones: sudo apt install iputils-ping"
fi

systemctl daemon-reload || true
if [ -f /etc/labkeeper/config.yaml ] && [ -f /etc/labkeeper/secret ]; then
  systemctl enable labkeeper.service >/dev/null 2>&1 || true
  systemctl restart labkeeper.service || true
  echo "labkeeper restarted. Status: labkeeper status"
else
  echo "labkeeper installed but not started. Next steps are in /usr/share/labkeeper/README.md"
fi
