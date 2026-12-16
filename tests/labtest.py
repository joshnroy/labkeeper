"""Shared helpers for the tests: a small fake lab with a fixed clock."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from labkeeper.config import Config, Machine, Plug, default_config
from labkeeper.health import HealthWatcher
from labkeeper.monitor import Monitor, PeerView, ProbeResult, SelfInfo
from labkeeper.network import NetProbe, NetWatcher
from labkeeper.power import PlugError
from labkeeper.state import STATE_UP, Store, open_store

START = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
SECRET = b"0123456789abcdef0123"


def inline(f: Callable[[], None]) -> None:
    """A Spawn that runs the work at once, so tests are deterministic."""
    f()


def lab_config(tmp_path: Path) -> Config:
    c = default_config()
    c.dry_run = False
    c.state_dir = str(tmp_path)
    c.machines = [
        Machine(name="node-2", mac="aa:aa:aa:aa:aa:02", address="10.0.0.2", broadcast="10.0.0.255"),
        Machine(name="alpha", mac="aa:aa:aa:aa:aa:01", address="10.0.0.1", broadcast="10.0.0.255"),
        Machine(name="node-1", mac="aa:aa:aa:aa:aa:03", address="10.0.0.3", broadcast="10.0.0.255"),
        Machine(name="far", mac="aa:aa:aa:aa:aa:04", address="10.9.0.4", broadcast="10.9.0.255"),
    ]
    c.validate()
    return c


@dataclass
class FakeLab:
    t: datetime = START
    state: dict[str, str] = field(default_factory=dict)
    woke: list[str] = field(default_factory=list)

    def advance(self, d: timedelta) -> None:
        self.t += d


def new_test_monitor(tmp_path: Path, self_name: str) -> tuple[Monitor, FakeLab]:
    cfg = lab_config(tmp_path)
    st = open_store(cfg.state_dir)
    h = HealthWatcher(cfg, self_name, st)
    mon = Monitor(cfg, self_name, st, h, SECRET)
    lab = FakeLab()
    for m in cfg.machines:
        lab.state[m.name] = STATE_UP
    mon.now = lambda: lab.t

    def probe(m: Machine) -> ProbeResult:
        s = lab.state[m.name]
        if s == STATE_UP:
            return ProbeResult(s, "", SelfInfo(name=m.name))
        return ProbeResult(s, "", None)

    def wake(m: Machine) -> None:
        lab.woke.append(m.name)

    mon.probe_fn = probe
    mon.wake_fn = wake
    mon.spawn = inline
    return mon, lab


def view(mon: Monitor, name: str) -> PeerView:
    return mon.view(name)


# --- health and network ------------------------------------------------------

BAD = {"sshd": "connection refused", "fork": "ok", "disk": "ok"}
GOOD = {"sshd": "ok", "fork": "ok", "disk": "ok"}


@dataclass
class Clock:
    t: datetime = START

    def advance(self, d: timedelta) -> None:
        self.t += d


@dataclass
class Counter:
    n: int = 0


def new_test_health(tmp_path: Path, dry: bool) -> tuple[HealthWatcher, Clock, Counter]:
    cfg = lab_config(tmp_path)
    cfg.dry_run = dry
    st = open_store(cfg.state_dir)
    h = HealthWatcher(cfg, "alpha", st)
    clock, reboots = Clock(), Counter()
    h.now = lambda: clock.t
    h.uptime = lambda: 86400.0

    def reboot() -> None:
        reboots.n += 1

    h.reboot = reboot
    h.spawn = inline
    h.step(GOOD)
    return h, clock, reboots


def new_test_net(tmp_path: Path, dry: bool) -> tuple[NetWatcher, Clock, Counter]:
    h, clock, _ = new_test_health(tmp_path, dry)
    n = NetWatcher(h.cfg, "alpha", h.store, h, lambda: 0)
    n.now = h.now
    restarts = Counter()

    def restart() -> tuple[str, None]:
        restarts.n += 1
        return "ok", None

    n.restart = restart
    n.spawn = inline
    n.step(NetProbe(ok=True, detail="gateway answers"))
    return n, clock, restarts


NET_DOWN = NetProbe(ok=False, iface="wlp3s0", gateway="192.168.0.1", wifi=True, detail="gateway doesn't answer")


def count_events(st: Store, substr: str) -> int:
    return sum(1 for e in st.events() if substr in e.text)


# --- plugs -------------------------------------------------------------------

class FakePlugs:
    def __init__(self) -> None:
        self.on: dict[str, bool] = {}
        self._calls: list[str] = []
        self.fail = False

    def state(self, p: Plug) -> bool:
        if self.fail:
            raise PlugError("no answer")
        return self.on.get(p.address, False)

    def set(self, p: Plug, on: bool) -> None:
        if self.fail:
            raise PlugError("no answer")
        self.on[p.address] = on
        self._calls.append(f"{p.address}={'true' if on else 'false'}")

    def calls(self) -> list[str]:
        return list(self._calls)


def new_plug_monitor(tmp_path: Path, self_name: str) -> tuple[Monitor, FakeLab, FakePlugs]:
    """Every machine gets a plug, and power cycling is on."""
    mon, lab = new_test_monitor(tmp_path, self_name)
    mon.cfg.features.power_cycle = True
    fp = FakePlugs()
    for m in mon.cfg.machines:
        m.plug = Plug(type="wiz", address="10.0.1." + m.mac[-1:])
        fp.on[m.plug.address] = True
    mon.plugs = fp
    mon.sleep = lambda s: None
    mon.spawn = inline
    return mon, lab, fp


def events_have(mon: Monitor, sub: str) -> bool:
    return any(sub in e.text for e in mon.store.events())
