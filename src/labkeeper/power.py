"""Power-cycling stuck machines through smart plugs (WiZ, local UDP API).

Used only when features.power_cycle is on, and only for machines with a plug.
"""

from __future__ import annotations

import json
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable, Protocol

from .state import STATE_DOWN, STATE_NOT_RESPONDING, STATE_SELF, STATE_UP, REACHED_STATES
from .util import LabkeeperError, errno_text, fmt_round, format_duration, go_value, join_host_port, quote, split_host_port

if TYPE_CHECKING:
    import threading

    from .config import Config, Machine, Plug
    from .monitor import PeerState
    from .network import NetWatcher
    from .state import Store
    from .util import Spawn

WIZ_PORT = "38899"


class PlugError(Exception):
    pass


class PlugDriver(Protocol):
    """Talks to plugs. Swapped out in tests."""

    def state(self, p: Plug) -> bool:
        """Whether the plug is on. Raises PlugError when it can't tell."""

    def set(self, p: Plug, on: bool) -> None:
        """Turn the plug on or off. Raises PlugError on failure."""


class WizDriver:
    def __init__(self, timeout: timedelta) -> None:
        self.timeout = timeout.total_seconds()

    def call(self, p: Plug, req: dict[str, Any]) -> dict[str, Any]:
        """Send one JSON command to a WiZ plug and return its reply. UDP can
        drop packets, so it tries three times."""
        addr = p.address
        try:
            split_host_port(addr)
        except ValueError:
            addr = join_host_port(addr, WIZ_PORT)
        host, port = split_host_port(addr)
        body = json.dumps(req, separators=(",", ":")).encode()
        last_err = ""
        for _ in range(3):
            try:
                infos = socket.getaddrinfo(host, int(port or 0), type=socket.SOCK_DGRAM)
            except (OSError, ValueError) as e:
                raise PlugError(f"dial udp {addr}: {e}") from None
            fam, typ, proto, _, sa = infos[0]
            s = socket.socket(fam, typ, proto)
            try:
                s.settimeout(self.timeout)
                s.connect(sa)
                s.send(body)
                data = s.recv(2048)
            except (socket.timeout, TimeoutError):
                last_err = f"read udp {_sockname(s)}->{addr}: i/o timeout"
                continue
            except OSError as e:
                last_err = f"read udp {_sockname(s)}->{addr}: {errno_text(e)}"
                continue
            finally:
                s.close()
            try:
                out = json.loads(data)
            except ValueError:
                raise PlugError("plug sent something that isn't JSON") from None
            if not isinstance(out, dict):
                raise PlugError("plug sent something that isn't JSON")
            if "error" in out:
                raise PlugError(f"plug said: {go_value(out['error'])}")
            return out
        raise PlugError(f"no answer from plug at {addr} (is Allow local communication on in the WiZ app?): {last_err}")

    def state(self, p: Plug) -> bool:
        out = self.call(p, {"method": "getPilot", "params": {}})
        res = out.get("result")
        on = res.get("state") if isinstance(res, dict) else None
        if not isinstance(on, bool):
            raise PlugError("plug didn't say whether it is on")
        return on

    def set(self, p: Plug, on: bool) -> None:
        out = self.call(p, {"method": "setPilot", "params": {"state": on}})
        res = out.get("result")
        if not (isinstance(res, dict) and res.get("success") is True):
            raise PlugError("plug didn't confirm")


def _sockname(s: socket.socket) -> str:
    try:
        host, port = s.getsockname()[:2]
        return join_host_port(host, str(port))
    except OSError:
        return "?"


def power_cycle(d: PlugDriver, p: Plug, off_for: timedelta, sleep: Callable[[float], None]) -> None:
    """Turn a plug off, wait, and turn it back on, checking that it really is
    on again. It tries hard not to leave a machine without power."""
    try:
        d.set(p, False)
    except PlugError as e:
        raise PlugError(f"turning plug off: {e}") from None
    sleep(off_for.total_seconds())
    err = ""
    for _ in range(10):
        try:
            d.set(p, True)
            try:
                if d.state(p):
                    return
                err = "plug still reads off"
            except PlugError as e:
                err = str(e)
        except PlugError as e:
            err = str(e)
        sleep(3)
    raise PlugError(f"PLUG MAY BE LEFT OFF, turning it back on failed: {err}")


class PowerMixin:
    """The Monitor's power-cycling decisions."""

    if TYPE_CHECKING:
        cfg: Config
        self_name: str
        store: Store
        peers: dict[str, PeerState]
        plugs: PlugDriver | None
        net: NetWatcher | None
        sleep: Callable[[float], None]
        spawn: Spawn
        alert: Callable[[str], None]
        isolated_noted: bool
        _lock: threading.Lock

    def _cycler_locked(self, target: Machine) -> str:
        """Which machine power-cycles target: the first live machine by name
        other than the target. Plugs are reached by IP, so unlike wakes this
        doesn't need the same subnet."""
        for m in self.cfg.machines:
            if m.name == target.name:
                continue
            if self.peers[m.name].view.state in (STATE_SELF, STATE_UP):
                return m.name
        return ""

    def read_plugs(self) -> dict[str, str]:
        """Ask every plug whether it is on. Call it without the lock held."""
        out: dict[str, str] = {}
        plugs = self.plugs
        if not self.cfg.features.power_cycle or plugs is None:
            return out
        with_plugs = [m for m in self.cfg.machines if m.plug is not None]
        if not with_plugs:
            return out

        def one(m: Machine) -> str:
            assert m.plug is not None
            try:
                return "on" if plugs.state(m.plug) else "off"
            except Exception as e:  # noqa: BLE001 - any failure is shown on the page
                return f"no answer: {e}"

        with ThreadPoolExecutor(max_workers=len(with_plugs)) as ex:
            for m, s in zip(with_plugs, ex.map(one, with_plugs), strict=True):
                out[m.name] = s
        return out

    def _cycle_reason_locked(self, ps: PeerState, now: datetime) -> str:
        """Why the machine should be power-cycled now, or ""."""
        pc = self.cfg.power
        v = ps.view
        q = ps.quiet_since
        if v.state == STATE_NOT_RESPONDING and q is not None and now - q >= pc.not_responding_after:
            return f"answers ping but nothing else for {fmt_round(now - q, timedelta(minutes=1))}"
        if v.state == STATE_DOWN and self.cfg.features.wake and v.wakes >= pc.after_wakes:
            return f"still off after {v.wakes} wakes"
        if v.state == STATE_DOWN and not self.cfg.features.wake and q is not None and now - q >= pc.down_after:
            return f"no answer for {fmt_round(now - q, timedelta(minutes=1))}"
        return ""

    def _decide_cycles_locked(self, now: datetime) -> tuple[list[Machine], list[str]]:
        """The machines this agent should power-cycle now, and alerts to send."""
        todo: list[Machine] = []
        alerts: list[str] = []
        if not self.cfg.features.power_cycle:
            return todo, alerts
        pc = self.cfg.power
        # If this machine reaches none of the others, the problem is more
        # likely its own network than every other machine at once.
        others = reached = 0
        for name, ps in self.peers.items():
            if name == self.self_name:
                continue
            others += 1
            if ps.view.state in REACHED_STATES:
                reached += 1
        if others >= 2 and reached == 0:
            if not self.isolated_noted:
                self.isolated_noted = True
                self.store.add_event(self.self_name, "power", "reaches no other machine, so it won't power-cycle "
                                     "anyone (its own network may be down)")
            return todo, alerts
        self.isolated_noted = False
        if self.net is not None and self.cfg.features.network_recovery:
            if self.net.status().failing_since is not None:
                return todo, alerts
        for m in self.cfg.machines:
            if m.plug is None or m.name == self.self_name:
                continue
            ps = self.peers[m.name]
            v = ps.view
            why = self._cycle_reason_locked(ps, now)
            if not why or v.paused is not None:
                continue
            if self._cycler_locked(m) != self.self_name:
                continue
            if v.plug == "off":
                if not ps.plug_off_noted:
                    ps.plug_off_noted = True
                    self.store.add_event(m.name, "power", f"{why}, but its plug is switched off; leaving it off "
                                         "(someone may have turned it off on purpose)")
                continue
            recent = 0
            last: datetime | None = None
            for t in ps.cycles:
                if now - t < timedelta(hours=24):
                    recent += 1
                if last is None or t > last:
                    last = t
            if last is not None and now - last < pc.min_gap:
                continue
            if recent >= pc.max_per_day:
                if not ps.cycle_limit_noted:
                    ps.cycle_limit_noted = True
                    msg = f"{m.name} {why}, but it was already power-cycled {recent} times today; needs a person."
                    self.store.add_event(m.name, "attention", msg)
                    alerts.append(msg)
                continue
            ps.cycles.append(now)
            if self.cfg.dry_run:
                self.store.add_event(m.name, "dry-run", f"would power-cycle through its plug at {m.plug.address}: {why}")
                continue
            self.store.add_event(m.name, "power", f"power-cycling through its plug at {m.plug.address}: {why}")
            alerts.append(f"power-cycling {m.name} through its plug: {why}")
            todo.append(m)
        return todo, alerts

    def run_cycle(self, m: Machine, by: str) -> None:
        assert m.plug is not None and self.plugs is not None
        try:
            power_cycle(self.plugs, m.plug, self.cfg.power.off_for, self.sleep)
        except PlugError as e:
            msg = f"power cycle of {m.name} failed: {e}"
            self.store.add_event(m.name, "attention", msg)
            self.alert(msg)
            return
        self.store.add_event(m.name, "power", f"power cycle done ({by}); plug is on again")

    def manual_power_cycle(self, name: str, by: str) -> None:
        """Cycle a machine's plug because a person asked. Like a wake by
        hand, it goes even in dry run and even while paused."""
        if not self.cfg.features.power_cycle:
            raise LabkeeperError("power cycling is off (features.power_cycle)")
        m = self.cfg.machine(name)
        if m is None:
            raise LabkeeperError(f"no machine {quote(name)}")
        if m.plug is None:
            raise LabkeeperError(f"{name} has no plug in the config")
        if m.name == self.self_name:
            raise LabkeeperError(f"{name} can't power-cycle itself (it couldn't turn its plug back on); "
                                 "use another machine's page")
        self.store.add_event(m.name, "power", f"power cycle asked for by hand ({by})")
        self.spawn(lambda: self.run_cycle(m, "by hand, " + by))


def off_for_text(cfg: Config) -> str:
    return format_duration(cfg.power.off_for)
