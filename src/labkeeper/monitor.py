"""Watches the other machines: probes each one every minute, works out what
state it is in, and wakes the ones that are off or asleep."""

from __future__ import annotations

import copy
import http.client
import json
import subprocess
import threading
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Callable

from . import VERSION, sysinfo
from .health import HealthStatus, HealthWatcher, check_sshd, dial_tcp
from .network import NetStatus, NetWatcher, net_status
from .power import PlugDriver, PowerMixin, WizDriver
from .state import (STATE_AGENT_DOWN, STATE_DOWN, STATE_NOT_RESPONDING, STATE_SELF, STATE_UNKNOWN,
                    STATE_UNREACHABLE, STATE_UP, REACHED_STATES, Pause, Store)
from .sysinfo import GPU
from .util import (LabkeeperError, Spawn, every_loop, fmt_local_day_time, fmt_round, format_duration, from_json,
                   host_only, host_port, http_open, jf, quote, spawn_thread, utcnow)
from .wol import send_wake

if TYPE_CHECKING:
    from .config import Config, Machine
    from .watchdog import Watchdog

ONE_SECOND = timedelta(seconds=1)
ONE_MINUTE = timedelta(minutes=1)


@dataclass
class SelfInfo:
    """What an agent reports about its own machine (GET /api/self)."""

    name: str = ""
    hostname: str = ""
    version: str = ""
    dry_run: bool = False
    time: datetime | None = None
    uptime_sec: float = 0.0
    load1: float = 0.0
    cpus: int = 0
    mem_total_mb: float = 0.0
    mem_avail_mb: float = 0.0
    disk_free_gb: float = 0.0
    disk_total_gb: float = 0.0
    gpus: list[GPU] = field(default_factory=list, metadata=jf(nullempty=True))
    wake_on_lan: str = ""  # e.g. "g" (on), "d" (off), "" unknown
    nic: str = ""
    watchdog: str = ""  # what we know about the hardware watchdog
    health: HealthStatus = field(default_factory=HealthStatus)
    network: NetStatus = field(default_factory=NetStatus)
    pauses: list[Pause] = field(default_factory=list, metadata=jf(nullempty=True))
    # This machine's own IPv4 addresses, so people can see when the router
    # has handed it a new one.
    addresses: list[str] = field(default_factory=list, metadata=jf(nullempty=True))


@dataclass
class PeerView:
    name: str = ""
    note: str = field(default="", metadata=jf(omitempty=True))
    mac: str = ""
    address: str = ""
    state: str = ""
    detail: str = field(default="", metadata=jf(omitempty=True))
    last_seen: datetime | None = field(default=None, metadata=jf(omitempty=True))
    quiet_since: datetime | None = field(default=None, metadata=jf(omitempty=True))
    info: SelfInfo | None = field(default=None, metadata=jf(omitempty=True))
    wakes: int = 0
    last_wake: datetime | None = field(default=None, metadata=jf(omitempty=True))
    next_wake: datetime | None = field(default=None, metadata=jf(omitempty=True))
    sender: str = field(default="", metadata=jf(omitempty=True))
    needs_attention: bool = False
    # Whether this machine's SSH server answers at the configured address,
    # as seen from the machine showing the page.
    ssh: str = field(default="", metadata=jf(omitempty=True))
    paused: Pause | None = field(default=None, metadata=jf(omitempty=True))
    # The smart plug's state when the machine has one and power cycling is
    # on: "on", "off" or "no answer: ...".
    plug: str = field(default="", metadata=jf(omitempty=True))


@dataclass
class PeerState:
    view: PeerView
    quiet_since: datetime | None = None  # first failed probe of this outage
    next_wake: datetime | None = None
    attention: bool = False
    # Power cycles this agent did or would have done (dry run).
    cycles: list[datetime] = field(default_factory=list)
    plug_off_noted: bool = False
    cycle_limit_noted: bool = False


@dataclass
class ProbeResult:
    state: str
    detail: str = ""
    info: SelfInfo | None = None


def describe_pause(p: Pause, now: datetime) -> str:
    if not p.active(now):
        return "resumed"
    s = "paused until " + fmt_local_day_time(p.until)
    if p.reason:
        s += f" ({p.reason})"
    if p.by:
        s += f" by {p.by}"
    return s


def ssh_probe(addr: str, timeout: float) -> str:
    """"" when SSH answers with a banner, otherwise why not."""
    err = check_sshd(host_port(addr, "22"), timeout)
    if err is not None:
        return f"SSH not answering at {host_only(addr)}: {err}"
    return ""


class Monitor(PowerMixin):
    def __init__(self, cfg: Config, self_name: str, store: Store, health: HealthWatcher, secret: bytes) -> None:
        self.cfg = cfg
        self.self_name = self_name
        self.store = store
        self.health = health
        self.net: NetWatcher | None = None
        self.wdog: Watchdog | None = None
        self.slow = sysinfo.SlowInfo()
        self.secret = secret
        self.alert: Callable[[str], None] = lambda msg: None
        self._lock = threading.Lock()
        self.peers: dict[str, PeerState] = {}
        self.now: Callable[[], datetime] = utcnow
        # Swappable for tests.
        self.probe_fn: Callable[[Machine], ProbeResult] = self.probe
        self.wake_fn: Callable[[Machine], None] = lambda m: send_wake(m, cfg.peer.wol_port)
        self.plugs: PlugDriver | None = WizDriver(cfg.power.timeout)
        self.sleep: Callable[[float], None] = _sleep
        self.spawn: Spawn = spawn_thread  # runs slow work; tests run it inline
        # Set when this agent last skipped cycles because it reached no peers.
        self.isolated_noted = False
        for m in cfg.machines:
            st = STATE_SELF if m.name == self_name else STATE_UNKNOWN
            self.peers[m.name] = PeerState(PeerView(name=m.name, note=m.note, mac=m.mac, address=m.address, state=st))

    def self_info(self) -> SelfInfo:
        """This machine's report."""
        tot, av = sysinfo.meminfo()
        df, dt = sysinfo.disk_free("/")
        gpus, wol, nic, wd = self.slow.get()
        load = sysinfo.read_float_fields("/proc/loadavg")
        pauses = sorted(self.store.pauses().values(), key=lambda p: p.machine)
        return SelfInfo(name=self.self_name, hostname=sysinfo.hostname(), version=VERSION, dry_run=self.cfg.dry_run,
                        time=utcnow(), uptime_sec=sysinfo.uptime_sec(), load1=load[0] if load else 0.0,
                        cpus=sysinfo.proc_count(), mem_total_mb=tot, mem_avail_mb=av, disk_free_gb=df,
                        disk_total_gb=dt, gpus=gpus, wake_on_lan=wol, nic=nic,
                        watchdog=wd + "; " + self._wdog_status(), health=self.health.status(),
                        network=net_status(self.net), pauses=pauses, addresses=sysinfo.lan_addresses())

    def reachable_peers(self) -> int:
        """The other lab machines that answered anything on the last round.
        The network watcher uses it: if they answer, this machine's network works."""
        with self._lock:
            return sum(1 for name, p in self.peers.items()
                       if name != self.self_name and p.view.state in REACHED_STATES)

    def _wdog_status(self) -> str:
        return "not armed" if self.wdog is None else self.wdog.status()

    def probe(self, m: Machine) -> ProbeResult:
        """Ask a peer's agent for its report, then fall back to SSH and ping."""
        t = self.cfg.peer.probe_timeout.total_seconds()
        try:
            with http_open(self.cfg.agent_url(m) + "/api/self", timeout=t) as resp:
                body = resp.read()
                status = f"{resp.status} {resp.reason}"
                code = resp.status
            try:
                if code != 200:
                    raise ValueError(status)
                si = from_json(SelfInfo, json.loads(body))
            except (ValueError, TypeError, LabkeeperError):
                return ProbeResult(STATE_AGENT_DOWN, f"agent answered {status}")
            return ProbeResult(STATE_UP, ssh_probe(m.address, t), si)
        except urllib.error.HTTPError as e:
            reason = e.reason or http.client.responses.get(e.code, "")
            return ProbeResult(STATE_AGENT_DOWN, f"agent answered {e.code} {reason}")
        except (OSError, http.client.HTTPException, ValueError):
            pass
        try:
            dial_tcp(host_port(m.address, "22"), t).close()
            return ProbeResult(STATE_AGENT_DOWN, "SSH answers but labkeeper doesn't")
        except OSError:
            pass
        secs = str(int(t)) if int(t) > 0 else "1"
        try:
            ok = subprocess.run(["ping", "-c", "1", "-W", secs, host_only(m.address)], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, check=False).returncode == 0
        except OSError:
            ok = False
        if ok:
            return ProbeResult(STATE_NOT_RESPONDING, "answers ping only; probably frozen")
        return ProbeResult(STATE_UNREACHABLE, "no answer")

    def tick(self) -> None:
        """Probe every peer once and act on the results."""
        others = [m for m in self.cfg.machines if m.name != self.self_name]
        with ThreadPoolExecutor(max_workers=len(others) + 1) as ex:
            plug_future = ex.submit(self.read_plugs)
            futures = [(m, ex.submit(self.probe_fn, m)) for m in others]
            res = {m.name: f.result() for m, f in futures}
            plug_states = plug_future.result()
        with self._lock:
            for name, ps in self.peers.items():
                ps.view.plug = plug_states.get(name, "")
        for name, r in res.items():
            if r.info is None:
                continue
            for p in r.info.pauses:
                if self.store.merge_pause(p):
                    self.store.add_event(p.machine, "pause", f"learned from {name}: {describe_pause(p, self.now())}")
        self.apply(res)

    def wake_interval(self, n: int) -> timedelta:
        """The wait after the n-th wake (n starts at 1)."""
        b = self.cfg.peer.wake_backoff
        if n - 1 < len(b):
            return b[n - 1]
        return self.cfg.peer.wake_max_interval

    def _sender_locked(self, target: Machine) -> str:
        """Which machine sends the wake for target: the first live machine,
        sorted by name, that shares the target's subnet."""
        for m in self.cfg.machines:  # already sorted by name
            if m.name == target.name or m.broadcast != target.broadcast:
                continue
            if self.peers[m.name].view.state in (STATE_SELF, STATE_UP):
                return m.name
        return ""

    def apply(self, res: dict[str, ProbeResult]) -> None:
        now = self.now()
        store = self.store
        to_wake: list[Machine] = []
        alerts: list[str] = []
        with self._lock:
            # First record what we saw, so the sender choice uses fresh states.
            for name, r in res.items():
                ps = self.peers[name]
                v = ps.view
                v.detail = "" if r.state == STATE_UP else r.detail
                if r.state == STATE_UP:
                    if v.state in (STATE_DOWN, STATE_UNREACHABLE, STATE_NOT_RESPONDING):
                        gone = f" after {fmt_round(now - ps.quiet_since, ONE_SECOND)}" if ps.quiet_since else ""
                        woke = f", {v.wakes} wake(s) sent" if v.wakes > 0 else ""
                        store.add_event(name, "back", f"back online{gone}{woke}")
                    ssh = r.detail or "ok"
                    if v.state == STATE_UP and v.ssh == "ok" and ssh != "ok":
                        store.add_event(name, "ssh", f"on, but {ssh}")
                    if v.state == STATE_UP and v.ssh not in ("ok", "") and ssh == "ok":
                        store.add_event(name, "ssh", "SSH answering again")
                    if v.info is not None and r.info is not None and v.info.addresses != r.info.addresses:
                        store.add_event(name, "address", f"addresses changed from {', '.join(v.info.addresses)} "
                                        f"to {', '.join(r.info.addresses)}")
                    v.ssh = ssh
                    v.state, v.info, v.last_seen = STATE_UP, r.info, now
                    ps.quiet_since, ps.next_wake, ps.attention = None, None, False
                    ps.plug_off_noted = ps.cycle_limit_noted = False
                    v.wakes, v.last_wake, v.next_wake, v.quiet_since, v.sender = 0, None, None, None, ""
                    v.needs_attention = False
                elif r.state == STATE_AGENT_DOWN:
                    if v.state != STATE_AGENT_DOWN:
                        store.add_event(name, "agent", "machine is on but labkeeper isn't answering")
                    v.state = STATE_AGENT_DOWN
                    ps.quiet_since = ps.next_wake = None
                    v.quiet_since, v.next_wake, v.sender = None, None, ""
                else:  # not-responding or unreachable
                    if ps.quiet_since is None:
                        ps.quiet_since = now
                    v.quiet_since = ps.quiet_since
                    if r.state == STATE_NOT_RESPONDING:
                        v.state = STATE_NOT_RESPONDING
                    elif now - ps.quiet_since >= self.cfg.peer.down_after:
                        if v.state != STATE_DOWN:
                            store.add_event(name, "down", f"no answer for "
                                            f"{fmt_round(now - ps.quiet_since, ONE_SECOND)}: off or asleep")
                        v.state = STATE_DOWN
                    else:
                        v.state = STATE_UNREACHABLE
            # Then decide about wakes.
            for m in self.cfg.machines:
                ps = self.peers[m.name]
                v = ps.view
                v.paused = store.paused_until(m.name, now)
                if (v.state == STATE_NOT_RESPONDING and ps.quiet_since is not None
                        and now - ps.quiet_since > timedelta(minutes=15) and not ps.attention and v.paused is None):
                    ps.attention = v.needs_attention = True
                    fix = "Needs a person or a smart plug."
                    if self.cfg.features.power_cycle and m.plug is not None:
                        fix = f"Its plug will power-cycle it at {format_duration(self.cfg.power.not_responding_after)}."
                    msg = (f"{m.name} answers ping but nothing else for {fmt_round(now - ps.quiet_since, ONE_MINUTE)}; "
                           f"its watchdog should have rebooted it. {fix}")
                    store.add_event(m.name, "attention", msg)
                    alerts.append(msg)
                if v.state != STATE_DOWN or not self.cfg.features.wake:
                    v.sender, v.next_wake = "", None
                    continue
                v.sender = self._sender_locked(m)
                if v.paused is not None:
                    v.next_wake = None
                    continue
                if ps.next_wake is None:
                    ps.next_wake = now
                if now < ps.next_wake:
                    v.next_wake = ps.next_wake
                    continue
                # A wake is due. Everyone advances the schedule; only the sender sends.
                v.wakes += 1
                v.last_wake = now
                ps.next_wake = now + self.wake_interval(v.wakes)
                v.next_wake = ps.next_wake
                if v.sender == "":
                    store.add_event(m.name, "wake", f"wake {v.wakes} due, but no live machine shares its subnet")
                elif v.sender != self.self_name:
                    pass  # Someone else sends this one.
                elif self.cfg.dry_run:
                    store.add_event(m.name, "dry-run", f"would send wake {v.wakes} to {m.mac} via {m.broadcast}")
                else:
                    to_wake.append(m)
                if v.wakes >= self.cfg.peer.escalate_after_wakes and not ps.attention:
                    ps.attention = v.needs_attention = True
                    msg = f"{m.name} is still off after {v.wakes} wakes. Check its power, cable and BIOS settings."
                    store.add_event(m.name, "attention", msg)
                    if v.sender == self.self_name:
                        alerts.append(msg)
            to_cycle, cycle_alerts = self._decide_cycles_locked(now)
            alerts += cycle_alerts
        for m in to_cycle:
            self.spawn(lambda m=m: self.run_cycle(m, "automatic"))
        for m in to_wake:
            try:
                self.wake_fn(m)
            except (OSError, ValueError) as e:
                store.add_event(m.name, "wake", f"sending wake failed: {e}")
            else:
                store.add_event(m.name, "wake", f"sent wake to {m.mac} via {m.broadcast}")
        for a in alerts:
            self.alert(a)

    def views(self) -> list[PeerView]:
        """The cluster as this agent sees it, including itself."""
        si = self.self_info()
        now = self.now()
        out = []
        with self._lock:
            for m in self.cfg.machines:
                v = copy.copy(self.peers[m.name].view)
                if m.name == self.self_name:
                    v.info, v.last_seen = si, now
                    v.ssh = si.health.checks.get("sshd", "")
                p = self.store.paused_until(m.name, now)
                if p is not None:
                    v.paused = p
                out.append(v)
        return out

    def view(self, name: str) -> PeerView:
        """A copy of one machine's view (for tests and the status line)."""
        with self._lock:
            return copy.copy(self.peers[name].view)

    def manual_wake(self, name: str, by: str) -> None:
        """Send a wake now because a person asked. It goes even in dry run,
        and from this machine even if another would normally send."""
        if not self.cfg.features.wake:
            raise LabkeeperError("waking is off (features.wake)")
        m = self.cfg.machine(name)
        if m is None:
            raise LabkeeperError(f"no machine {quote(name)}")
        if m.name == self.self_name:
            raise LabkeeperError(f"{name} can't wake itself")
        me = self.cfg.machine(self.self_name)
        assert me is not None
        if me.broadcast != m.broadcast:
            raise LabkeeperError(f"{name} is on another subnet ({m.broadcast}) than {self.self_name} "
                                 f"({me.broadcast}); ask a machine on its subnet")
        try:
            self.wake_fn(m)
        except (OSError, ValueError) as e:
            raise LabkeeperError(str(e)) from None
        self.store.add_event(name, "wake", f"wake sent by hand ({by})")

    def run(self, stop: threading.Event) -> None:
        every_loop(self.cfg.peer.check_every, stop, self.tick)


def _sleep(seconds: float) -> None:
    import time
    time.sleep(seconds)
