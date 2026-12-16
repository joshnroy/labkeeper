#!/bin/sh
# Takes out what packaging/install.sh put in: the service, /opt/labkeeper
# (the environment) and /usr/local/bin/labkeeper. Your config and secret in
# /etc/labkeeper and the state in /var/lib/labkeeper stay.
#
#   sudo ./packaging/uninstall.sh
#
# Run `sudo labkeeper setup -undo` first if you ran labkeeper setup: it needs
# the labkeeper command to put back what setup changed.
set -eu

if [ "$(id -u)" -ne 0 ]; then
  echo "uninstall.sh: needs root: sudo ./packaging/uninstall.sh" >&2
  exit 1
fi
if [ -f /var/lib/labkeeper/setup.json ] && [ "${1:-}" != --force ]; then
  echo "uninstall.sh: labkeeper setup changed this machine (Wake-on-LAN, sleep, panic reboot)." >&2
  echo "Put that back first with: sudo labkeeper setup -undo" >&2
  echo "or keep those changes and uninstall anyway with: sudo ./packaging/uninstall.sh --force" >&2
  exit 1
fi

if command -v systemctl >/dev/null 2>&1; then
  systemctl disable --now labkeeper.service >/dev/null 2>&1 || true
fi
rm -f /etc/systemd/system/labkeeper.service
if command -v systemctl >/dev/null 2>&1; then
  systemctl daemon-reload || true
fi
if [ -L /usr/local/bin/labkeeper ]; then
  case "$(readlink /usr/local/bin/labkeeper)" in
    /opt/labkeeper/*) rm -f /usr/local/bin/labkeeper ;;
  esac
fi
rm -rf /opt/labkeeper
rm -rf /usr/share/labkeeper
echo "labkeeper removed. Kept /etc/labkeeper (config and secret) and /var/lib/labkeeper (state)."
