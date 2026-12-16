"""Keeps the motherboard's watchdog chip from firing.

If the kernel freezes, nothing pets the chip and it resets the machine after
its timeout. A clean stop of labkeeper disarms the chip; a crash does not, so
systemd restarts labkeeper within seconds and it picks up again.
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING

from . import sysinfo
from .util import errno_text, os_error

try:  # Linux and macOS have fcntl; the watchdog itself is Linux only.
    import fcntl
except ImportError:  # pragma: no cover - not a POSIX system
    fcntl = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from .config import WatchdogConfig
    from .state import Store

# Linux watchdog ioctls (linux/watchdog.h).
WDIOC_KEEPALIVE = 0x80045705
WDIOC_SETTIMEOUT = 0xC0045706
WDIOC_GETTIMEOUT = 0x80045707


def watchdog_module(cfg_module: str) -> str:
    if cfg_module and cfg_module != "auto":
        return cfg_module
    return {"intel": "iTCO_wdt", "amd": "sp5100_tco"}.get(sysinfo.cpu_vendor(), "")


def _ioctl_int(fd: int, req: int, value: int = 0) -> int:
    """Pass an int to an ioctl and return the int it hands back."""
    assert fcntl is not None
    buf = bytearray(struct.pack("i", value))
    fcntl.ioctl(fd, req, buf, True)
    return int(struct.unpack("i", bytes(buf))[0])


class Watchdog:
    def __init__(self, cfg: WatchdogConfig, on: bool) -> None:
        self.cfg = cfg
        self.on = on  # features.watchdog
        self._lock = threading.Lock()
        self._status = ""

    def status(self) -> str:
        with self._lock:
            return self._status

    def _set(self, s: str) -> None:
        with self._lock:
            self._status = s

    def run(self, stop: threading.Event, dry_run: bool, store: Store, self_name: str) -> None:
        """Arm the chip and pet it every tenth of its timeout. dry_run leaves it alone."""
        if not self.on:
            self._set("off (features.watchdog)")
            return
        if dry_run:
            self._set("not armed (dry run)")
            return
        if not sys.platform.startswith("linux") or fcntl is None:
            self._set("not armed (the hardware watchdog needs Linux)")
            return
        dev = self.cfg.device
        try:
            os.stat(dev)
        except OSError:
            mod = watchdog_module(self.cfg.module)
            if mod:
                subprocess.run(["modprobe", mod], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                time.sleep(1)
        try:
            fd = os.open(dev, os.O_WRONLY)
        except OSError as e:
            err = os_error("open", dev, e)
            self._set(f"can't open {dev}: {err}")
            store.add_event(self_name, "watchdog", f"hardware watchdog not armed: {err}")
            return
        want = int(self.cfg.timeout.total_seconds())
        got = want
        try:
            got = _ioctl_int(fd, WDIOC_SETTIMEOUT, want)
        except OSError as e:
            # Some chips refuse long timeouts; keep whatever it has.
            try:
                got = _ioctl_int(fd, WDIOC_GETTIMEOUT)
            except OSError:
                pass
            store.add_event(self_name, "watchdog", f"chip refused {want}s timeout ({errno_text(e)}); using {got}s")
        try:
            got = _ioctl_int(fd, WDIOC_GETTIMEOUT)
        except OSError:
            pass
        self._set(f"armed, {got}s")
        store.add_event(self_name, "watchdog",
                        f"hardware watchdog armed: {dev} resets the machine if not petted for {got}s")
        every = min(max(got / 10, 1.0), 30.0)
        while not stop.wait(every):
            try:
                _ioctl_int(fd, WDIOC_KEEPALIVE)
            except OSError:
                try:
                    os.write(fd, b"\0")
                except OSError:
                    pass
        # Magic close: writing 'V' tells the driver this stop is on purpose.
        try:
            os.write(fd, b"V")
        except OSError:
            pass
        os.close(fd)
        self._set("disarmed (labkeeper stopped)")
