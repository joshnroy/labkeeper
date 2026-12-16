#!/bin/sh
# Builds labkeeper on Linux or macOS.
#
# It uses its own Go toolchain in .toolchain/ (downloaded once from go.dev),
# so nothing is installed system-wide and the system Go version doesn't matter.
# Output in dist/: the Linux binary, a tarball, and a .deb when dpkg-deb exists.
#
#   sh packaging/build.sh               # amd64 (default)
#   GOARCH=arm64 sh packaging/build.sh
set -eu
cd "$(dirname "$0")/.."
GO_VERSION=$(sed -n 's/^go \([0-9.]*\)$/\1/p' go.mod)
ARCH=${GOARCH:-amd64}

# --- toolchain ---------------------------------------------------------------
GO=.toolchain/go$GO_VERSION/bin/go
if [ ! -x "$GO" ]; then
  case "$(uname -s)" in Linux) HOS=linux ;; Darwin) HOS=darwin ;; *) echo "unsupported OS: $(uname -s)"; exit 1 ;; esac
  case "$(uname -m)" in x86_64|amd64) HARCH=amd64 ;; arm64|aarch64) HARCH=arm64 ;; *) echo "unsupported CPU: $(uname -m)"; exit 1 ;; esac
  echo "Downloading Go $GO_VERSION ($HOS-$HARCH) into .toolchain/ ..."
  mkdir -p ".toolchain/go$GO_VERSION"
  curl -fsSL "https://go.dev/dl/go$GO_VERSION.$HOS-$HARCH.tar.gz" | tar -xz -C ".toolchain/go$GO_VERSION" --strip-components=1
fi
GOTOOLCHAIN=local GOPATH="$PWD/.toolchain/gopath" GOCACHE="$PWD/.toolchain/cache" GOFLAGS=-modcacherw
export GOTOOLCHAIN GOPATH GOCACHE GOFLAGS
"$GO" version

# --- binary ------------------------------------------------------------------
VERSION=$(grep -o '"[0-9][^"]*"' main.go | head -1 | tr -d '"')
DEBVER=$(echo "$VERSION" | sed 's/-/~/')
mkdir -p dist
CGO_ENABLED=0 GOOS=linux GOARCH="$ARCH" "$GO" build -trimpath -ldflags "-s -w" -o dist/labkeeper .

# --- tarball (built on any OS) -----------------------------------------------
NAME="labkeeper-$VERSION-linux-$ARCH"
mkdir -p ".build/$NAME"
install -m 755 dist/labkeeper ".build/$NAME/labkeeper"
cp packaging/labkeeper.service packaging/config.example.yaml README.md ".build/$NAME/"
tar -C .build -czf "dist/$NAME.tar.gz" "$NAME"

# --- .deb (needs dpkg-deb, i.e. Debian or Ubuntu) ----------------------------
if ! command -v dpkg-deb >/dev/null 2>&1; then
  echo "dpkg-deb not found, so no .deb. Build on the Linux machine for the .deb, or use the tarball."
  ls -la dist
  exit 0
fi
P=.build/pkg
mkdir -p $P/DEBIAN $P/usr/bin $P/lib/systemd/system $P/usr/share/labkeeper $P/etc/labkeeper
install -m 755 dist/labkeeper $P/usr/bin/labkeeper
cp packaging/labkeeper.service $P/lib/systemd/system/
cp packaging/config.example.yaml README.md $P/usr/share/labkeeper/
cat > $P/DEBIAN/control <<CTL
Package: labkeeper
Version: $DEBVER
Architecture: $ARCH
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
dpkg-deb --root-owner-group --build $P "dist/labkeeper_${DEBVER}_$ARCH.deb" >/dev/null
ls -la dist
