"""Restarts networking, then reboots, when this machine loses its network.

This covers a machine that stays on but loses its network, so nobody can SSH
in and the other machines see it as down. Wake-on-LAN can't help there,
because the machine is already on.
"""

from __future__ import annotations

import copy
import ipaddress
import os
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Callable

from . import sysinfo
from .health import dial_tcp
from .util import Spawn, every_loop, fmt_local_date_time, fmt_round, jf, spawn_thread, utcnow

if TYPE_CHECKING:
    from .config import Config
    from .health import HealthWatcher
    from .state import Store

OFF_NOTE = "network recovery off (features.network_recovery)"


@dataclass
class NetStatus:
    ok: bool = True
    interface: str = field(default="", metadata=jf(omitempty=True))
    gateway: str = field(default="", metadata=jf(omitempty=True))
    wifi: bool = field(default=False, metadata=jf(omitempty=True))
    detail: str = field(default="", metadata=jf(omitempty=True))
    failing_since: datetime | None = field(default=None, metadata=jf(omitempty=True))
    restart_at: datetime | None = field(default=None, metadata=jf(omitempty=True))
    reboot_at: datetime | None = field(default=None, metadata=jf(omitempty=True))
    restarts: int = field(default=0, metadata=jf(omitempty=True))
    note: str = field(default="", metadata=jf(omitempty=True))


@dataclass
class NetProbe:
    ok: bool = False
    iface: str = ""
    gateway: str = ""
    wifi: bool = False
    detail: str = ""


def default_route() -> tuple[str, str]:
    """The IPv4 default route's card and gateway, from /proc/net/route."""
    text = sysinfo.read_text("/proc/net/route") or ""
    for line in text.split("\n")[1:]:
        f = line.split()
        if len(f) < 4 or f[1] != "00000000":
            continue
        try:
            raw = bytes.fromhex(f[2])
        except ValueError:
            continue
        if len(raw) != 4:
            continue
        # The kernel prints it little-endian.
        return f[0], str(ipaddress.IPv4Address(raw[::-1]))
    return "", ""


def is_wifi(iface: str) -> bool:
    return bool(iface) and os.path.exists(f"/sys/class/net/{iface}/wireless")


def ping_once(ip: str) -> bool:
    try:
        return subprocess.run(["ping", "-n", "-c", "1", "-W", "3", ip], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=5, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def dial_ok(addr: str) -> bool:
    try:
        dial_tcp(addr, 4).close()
        return True
    except OSError:
        return False


class NetWatcher:
    def __init__(self, cfg: Config, self_name: str, store: Store | None, health: HealthWatcher | None,
                 peers: Callable[[], int]) -> None:
        self.cfg = cfg
        self.self_name = self_name
        self.store = store
        self.health = health
        self._lock = threading.Lock()
        self._status = NetStatus()
        self._since: datetime | None = None  # None while the network works
        self._passed = False  # the network has worked at least once since start
        self._restarts = 0  # restarts in the current outage
        self.now: Callable[[], datetime] = utcnow
        self.restart: Callable[[], tuple[str, str | None]] = lambda: restart_networking(cfg.network.restart_command)
        self.spawn: Spawn = spawn_thread
        # Inputs to the check, swappable in tests.
        self.route_fn: Callable[[], tuple[str, str]] = default_route
        self.ping_fn: Callable[[str], bool] = ping_once
        self.dial_fn: Callable[[str], bool] = dial_ok
        self.peers_fn = peers  # lab machines that answered on the last round

    def status(self) -> NetStatus:
        with self._lock:
            return copy.copy(self._status)

    def probe(self) -> NetProbe:
        iface, gw = self.route_fn()
        p = NetProbe(iface=iface, gateway=gw, wifi=is_wifi(iface))
        tried = []
        if gw == "":
            tried.append("no default route")
        elif self.ping_fn(gw):
            p.ok, p.detail = True, f"gateway {gw} answers"
            return p
        else:
            tried.append(f"gateway {gw} doesn't answer ping")
        peers = self.peers_fn()
        if peers > 0:
            p.ok, p.detail = True, f"{peers} lab machine(s) answer"
            return p
        tried.append("no lab machine answers")
        for t in self.cfg.network.targets:
            if self.dial_fn(t):
                p.ok, p.detail = True, f"{t} answers"
                return p
        if self.cfg.network.targets:
            tried.append(", ".join(self.cfg.network.targets) + " don't answer")
        p.detail = "; ".join(tried)
        return p

    def step(self, p: NetProbe) -> None:
        """Take one check result and decide whether to restart networking or reboot."""
        assert self.store is not None and self.health is not None
        store = self.store
        now = self.now()
        with self._lock:
            st = self._status
            st.interface, st.gateway, st.wifi, st.detail = p.iface, p.gateway, p.wifi, p.detail
            st.ok = p.ok
            st.note = ""
            st.restart_at = st.reboot_at = None
            if p.ok:
                if self._since is not None:
                    store.add_event(self.self_name, "network",
                                    f"network back after {fmt_round(now - self._since, timedelta(seconds=1))} ({p.detail})")
                self._passed, self._since, self._restarts = True, None, 0
                st.failing_since, st.restarts = None, 0
                return
            if not self._passed:
                st.note = "the network hasn't worked since labkeeper started, so this isn't counted"
                return
            if self._since is None:
                self._since = now
                store.add_event(self.self_name, "network", f"network lost: {p.detail}")
            since = self._since
            st.failing_since = since
            cfg = self.cfg.network
            out = fmt_round(now - since, timedelta(seconds=1))
            restart_at = reboot_at = None
            zero = timedelta(0)
            if cfg.restart_after > zero and self._restarts < 2:
                restart_at = since + cfg.restart_after * (self._restarts + 1)
                st.restart_at = restart_at
            if cfg.reboot_after > zero:
                reboot_at = since + cfg.reboot_after
                st.reboot_at = reboot_at
            pause = store.paused_until(self.self_name, now)
            do_restart = restart_at is not None and now >= restart_at
            if do_restart and pause is not None:
                st.note = f"would restart networking, but paused until {fmt_local_date_time(pause.until)}"
                do_restart = False
            if do_restart:
                self._restarts += 1
                st.restarts = self._restarts
                if self.cfg.dry_run:
                    st.note = "dry run: would restart networking now"
                    store.add_event(self.self_name, "dry-run",
                                    f"would restart networking: no network for {out} ({p.detail})")
                else:
                    st.note = "restarting networking"
                    store.add_event(self.self_name, "network",
                                    f"restarting networking (try {self._restarts}): no network for {out} ({p.detail})")

                    def go() -> None:
                        msg, err = self.restart()
                        if err is not None:
                            store.add_event(self.self_name, "network", f"restarting networking failed: {err} {msg}")
                        else:
                            store.add_event(self.self_name, "network", f"networking restarted: {msg}")

                    self.spawn(go)
            do_reboot = reboot_at is not None and now >= reboot_at
        if not do_reboot:
            return
        # The health watcher applies the pause, boot grace and reboot limits.
        note, acted = self.health.request_reboot(f"no network for {out} ({p.detail})")
        with self._lock:
            self._status.note = note
            if acted and self.cfg.dry_run:
                # Start the clock again so a dry run logs this once per outage
                # cycle, not every 30 s.
                self._since, self._restarts = now, 0

    def run(self, stop: threading.Event) -> None:
        if not self.cfg.features.network_recovery:
            with self._lock:
                self._status.note = OFF_NOTE
            return
        every_loop(self.cfg.network.check_every, stop, lambda: self.step(self.probe()))


def net_status(n: NetWatcher | None) -> NetStatus:
    """The watcher's status; with no watcher, network recovery is off."""
    if n is None:
        return NetStatus(ok=True, note=OFF_NOTE)
    return n.status()


def restart_networking(command: str) -> tuple[str, str | None]:
    """Restart networking. Returns what ran with its output, and the error if it failed."""
    def run(name: str, *args: str) -> tuple[str, str | None]:
        label = " ".join([name, *args])
        try:
            p = subprocess.run([name, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90,
                               check=False)
        except subprocess.TimeoutExpired as e:
            out = (e.output or b"").decode("utf-8", "replace")
            return f"{label} {out}".strip(), sysinfo.exec_error(name, e)
        except OSError as e:
            return f"{label} ".strip(), sysinfo.exec_error(name, e)
        out = p.stdout.decode("utf-8", "replace")
        err = None
        if p.returncode != 0:
            err = sysinfo.exec_error(name, subprocess.CalledProcessError(p.returncode, name))
        return f"{label} {out}".strip(), err

    if command and command != "auto":
        return run("sh", "-c", command)
    if sysinfo.output("systemctl", "is-active", "NetworkManager") == "active":
        return run("systemctl", "restart", "NetworkManager")
    if sysinfo.output("systemctl", "is-active", "systemd-networkd") == "active":
        return run("systemctl", "restart", "systemd-networkd")
    return run("netplan", "apply")
