#!/bin/sh
# Builds dist/labkeeper (static binary), a .deb and a tarball.
set -eu
cd "$(dirname "$0")/.."
VERSION=$(grep -o '"[0-9][^"]*"' main.go | head -1 | tr -d '"')
DEBVER=$(echo "$VERSION" | sed 's/-/~/')
rm -rf dist && mkdir -p dist
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags "-s -w" -o dist/labkeeper .
P=$(mktemp -d)/pkg   # outside the source tree, which may not keep file modes
mkdir -p $P/DEBIAN $P/usr/bin $P/lib/systemd/system $P/usr/share/labkeeper $P/etc/labkeeper
install -m 755 dist/labkeeper $P/usr/bin/labkeeper
cp packaging/labkeeper.service $P/lib/systemd/system/
cp packaging/config.example.yaml README.md $P/usr/share/labkeeper/
cat > $P/DEBIAN/control <<CTL
Package: labkeeper
Version: $DEBVER
Architecture: amd64
Maintainer: labkeeper <https://github.com/joshnroy/labkeeper>
Depends: ethtool
Recommends: iputils-ping
Section: admin
Priority: optional
Description: Keeps lab machines on
 Each machine checks the others, wakes ones that are off or asleep with
 Wake-on-LAN, reboots itself cleanly when it hangs, and keeps the
 motherboard watchdog armed. Serves a status page on port 7171.
CTL
cat > $P/DEBIAN/postinst <<'PI'
#!/bin/sh
set -e
mkdir -p /var/lib/labkeeper
chmod 700 /etc/labkeeper
systemctl daemon-reload || true
if [ -f /etc/labkeeper/config.yaml ] && [ -f /etc/labkeeper/secret ]; then
  systemctl enable labkeeper.service >/dev/null 2>&1 || true
  systemctl restart labkeeper.service || true
  echo "labkeeper restarted. Status: labkeeper status"
else
  echo "labkeeper installed but not started. Next steps are in /usr/share/labkeeper/README.md"
fi
PI
cat > $P/DEBIAN/prerm <<'PR'
#!/bin/sh
set -e
if [ "$1" = remove ] || [ "$1" = purge ]; then
  systemctl disable --now labkeeper.service >/dev/null 2>&1 || true
fi
PR
chmod 755 $P/DEBIAN/postinst $P/DEBIAN/prerm
dpkg-deb --root-owner-group --build $P dist/labkeeper_${DEBVER}_amd64.deb >/dev/null
rm -rf $P
TD=$(mktemp -d); T=$TD/labkeeper-$VERSION-linux-amd64
mkdir -p $T && install -m 755 dist/labkeeper $T/labkeeper && cp packaging/labkeeper.service packaging/config.example.yaml README.md $T/
tar -C $TD -czf dist/$(basename $T).tar.gz $(basename $T) && rm -rf $TD
ls -la dist
