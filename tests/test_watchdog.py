"""The watchdog loop, with a plain file standing in for /dev/watchdog0."""

import sys
import threading
import time
from datetime import timedelta

import pytest

from labkeeper import watchdog
from labkeeper.config import WatchdogConfig
from labkeeper.state import open_store

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the watchdog runs on Linux only")


def test_arms_pets_and_disarms(tmp_path, monkeypatch):
    calls = []

    def fake_ioctl(fd, req, value=0):
        calls.append(req)
        return 10 if req in (watchdog.WDIOC_SETTIMEOUT, watchdog.WDIOC_GETTIMEOUT) else 0

    monkeypatch.setattr(watchdog, "_ioctl_int", fake_ioctl)
    dev = tmp_path / "watchdog0"
    dev.write_bytes(b"")
    st = open_store(str(tmp_path / "state"))
    w = watchdog.Watchdog(WatchdogConfig(device=str(dev), timeout=timedelta(seconds=10)), True)
    stop = threading.Event()
    t = threading.Thread(target=w.run, args=(stop, False, st, "alpha"))
    t.start()
    time.sleep(1.3)  # pets every timeout/10 = 1 s
    assert w.status() == "armed, 10s"
    stop.set()
    t.join(5)
    assert calls[0] == watchdog.WDIOC_SETTIMEOUT and watchdog.WDIOC_KEEPALIVE in calls
    assert dev.read_bytes() == b"V", "magic close tells the driver the stop is on purpose"
    assert w.status() == "disarmed (labkeeper stopped)"
    assert any("hardware watchdog armed" in e.text for e in st.events())


def test_off_and_dry_run_leave_it_alone(tmp_path):
    st = open_store(str(tmp_path))
    w = watchdog.Watchdog(WatchdogConfig(device=str(tmp_path / "none")), False)
    w.run(threading.Event(), False, st, "alpha")
    assert w.status() == "off (features.watchdog)"
    w = watchdog.Watchdog(WatchdogConfig(device=str(tmp_path / "none")), True)
    w.run(threading.Event(), True, st, "alpha")
    assert w.status() == "not armed (dry run)"
