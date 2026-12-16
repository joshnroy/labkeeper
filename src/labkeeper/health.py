"""Reboots this machine cleanly when it has been unhealthy for too long.

The hardware watchdog covers the case where the kernel itself is frozen; this
covers the case where the kernel runs but the machine is useless, such as heavy
memory thrashing or a dead SSH server.
"""

from __future__ import annotations

import copy
import os
import queue
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Callable

from . import sysinfo
from .util import (Spawn, every_loop, fmt_local_date_time, fmt_round, format_duration, jf, os_error, quote,
                   spawn_thread, split_host_port, utcnow)

if TYPE_CHECKING:
    from .config import Config
    from .state import Store

@dataclass
class HealthStatus:
    ok: bool = True
    checks: dict[str, str] = field(default_factory=dict)  # name -> "ok" or the error
    failing_since: datetime | None = field(default=None, metadata=jf(omitempty=True))
    reboot_at: datetime | None = field(default=None, metadata=jf(omitempty=True))
    note: str = field(default="", metadata=jf(omitempty=True))


# --- checks (each returns None when fine, else why not) ----------------------

def dial_error(network: str, addr: str, e: BaseException) -> str:
    """A failed connect, in Go's words: "dial tcp 10.0.0.2:22: connect: connection refused"."""
    if isinstance(e, socket.gaierror):
        return f"dial {network}: lookup {_host(addr)}: no such host"
    if isinstance(e, (socket.timeout, TimeoutError)):
        return f"dial {network} {addr}: i/o timeout"
    if isinstance(e, OSError):
        return f"dial {network} {addr}: connect: {(e.strerror or str(e)).lower()}"
    return f"dial {network} {addr}: {e}"


def _host(addr: str) -> str:
    try:
        return split_host_port(addr)[0]
    except ValueError:
        return addr


def dial_tcp(addr: str, timeout: float) -> socket.socket:
    """Connect to host:port. Raises OSError with Go-style text in args[0]."""
    try:
        host, port = split_host_port(addr)
        return socket.create_connection((host, int(port or 0)), timeout=timeout)
    except ValueError as e:
        raise OSError(f"dial tcp {addr}: {e}") from None
    except OSError as e:
        raise OSError(dial_error("tcp", addr, e)) from None


def check_sshd(addr: str, timeout: float) -> str | None:
    """None when an SSH server answers at addr with its banner."""
    try:
        c = dial_tcp(addr, timeout)
    except OSError as e:
        return str(e.args[0])
    with c:
        deadline = time.monotonic() + timeout
        buf = b""
        try:
            while b"\n" not in buf and len(buf) < 65536:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise socket.timeout()
                c.settimeout(left)
                chunk = c.recv(4096)
                if not chunk:
                    return "no SSH banner: EOF"
                buf += chunk
        except (socket.timeout, TimeoutError):
            return f"no SSH banner: read tcp {_sockname(c)}->{addr}: i/o timeout"
        except OSError as e:
            return f"no SSH banner: read tcp {_sockname(c)}->{addr}: {(e.strerror or str(e)).lower()}"
    line = buf.split(b"\n", 1)[0].decode("utf-8", "replace") + "\n"
    if not line.startswith("SSH-"):
        return f"unexpected banner {quote(line.strip())}"
    return None


def _sockname(c: socket.socket) -> str:
    try:
        host, port = c.getsockname()[:2]
        return f"{host}:{port}" if ":" not in host else f"[{host}]:{port}"
    except OSError:
        return "?"


def check_fork(timeout: float) -> str | None:
    try:
        p = subprocess.run(["/bin/true"], timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        return sysinfo.exec_error("/bin/true", e)
    except OSError as e:
        return sysinfo.exec_error("/bin/true", e)
    if p.returncode != 0:
        return sysinfo.exec_error("/bin/true", subprocess.CalledProcessError(p.returncode, "/bin/true"))
    return None


def check_disk(directory: str, timeout: float) -> str | None:
    done: queue.Queue[str | None] = queue.Queue(1)

    def write() -> None:
        p = os.path.join(directory, ".healthcheck")
        try:
            f = open(p, "w")
        except OSError as e:
            done.put(os_error("open", p, e))
            return
        err = None
        try:
            f.write(str(datetime.now()))
            f.flush()
            os.fsync(f.fileno())
        except OSError as e:
            err = os_error("write", p, e)
        finally:
            try:
                f.close()
            except OSError:
                pass
        done.put(err)

    threading.Thread(target=write, daemon=True).start()
    try:
        return done.get(timeout=timeout)
    except queue.Empty:
        return f"disk write took over {format_duration(timedelta(seconds=timeout))}"


def failing(r: dict[str, str]) -> str:
    return "; ".join(f"{k}: {v}" for k, v in r.items() if v != "ok" and not v.endswith("not counted)"))


class HealthWatcher:
    def __init__(self, cfg: Config, self_name: str, store: Store) -> None:
        self.cfg = cfg
        self.self_name = self_name
        self.store = store
        self._lock = threading.Lock()
        self._status = HealthStatus()
        self._since: datetime | None = None  # None when healthy
        # Only checks that have passed at least once since labkeeper started
        # count, so a machine with no SSH server isn't rebooted for that.
        self.passed: dict[str, bool] = {}
        self.reboot: Callable[[], str | None] = clean_reboot
        self.now: Callable[[], datetime] = utcnow
        self.uptime: Callable[[], float] = sysinfo.uptime_sec
        self.spawn: Spawn = spawn_thread

    def status(self) -> HealthStatus:
        with self._lock:
            s = copy.copy(self._status)
            s.checks = dict(self._status.checks)
            return s

    def set_note(self, note: str) -> None:
        with self._lock:
            self._status.note = note

    def run_checks(self) -> dict[str, str]:
        t = 10.0
        res: dict[str, str] = {}
        for name in self.cfg.health.checks:
            err = None
            if name == "sshd":
                err = check_sshd(self.cfg.health.ssh_address, t)
            elif name == "fork":
                err = check_fork(t)
            elif name == "disk":
                err = check_disk(self.cfg.state_dir, t)
            res[name] = err if err is not None else "ok"
        return res

    def step(self, results: dict[str, str]) -> None:
        """Take one round of check results and decide whether to reboot."""
        results = dict(results)
        now = self.now()
        with self._lock:
            ok = True
            for k, v in list(results.items()):
                if v == "ok":
                    self.passed[k] = True
                elif self.passed.get(k):
                    ok = False
                else:
                    results[k] = v + " (has never passed, so not counted)"
            st = self._status
            st.checks = results
            st.ok = ok
            st.note = ""
            st.reboot_at = None
            if ok:
                if self._since is not None:
                    self.store.add_event(self.self_name, "health",
                                         f"healthy again after {fmt_round(now - self._since, timedelta(seconds=1))}")
                self._since = None
                st.failing_since = None
                return
            if self._since is None:
                self._since = now
                self.store.add_event(self.self_name, "health", f"health check failing: {failing(results)}")
            since = self._since
            st.failing_since = since
            reboot_at = since + self.cfg.health.reboot_after
            st.reboot_at = reboot_at
            if now < reboot_at:
                return
            why = f"unhealthy for {fmt_round(now - since, timedelta(seconds=1))} ({failing(results)})"
            note, acted = self._reboot_locked(now, why)
            st.note = note
            if acted and self.cfg.dry_run:
                # Pretend it happened so the log isn't flooded every 30 s.
                self._since = now

    def request_reboot(self, why: str) -> tuple[str, bool]:
        """How other watchers (the network watcher) ask for a reboot. The same
        pause, boot grace and limits apply."""
        with self._lock:
            return self._reboot_locked(self.now(), why)

    def _reboot_locked(self, now: datetime, why: str) -> tuple[str, bool]:
        """Reboot unless a pause, the boot grace or the reboot limits stop it.

        Returns a note for the status page and whether it rebooted (in dry
        run: logged that it would have).
        """
        p = self.store.paused_until(self.self_name, now)
        if p is not None:
            return f"would reboot, but paused until {fmt_local_date_time(p.until)}", False
        up = timedelta(seconds=int(self.uptime()))
        if up < self.cfg.health.boot_grace:
            return f"would reboot, but booted only {fmt_round(up, timedelta(seconds=1))} ago", False
        recent = 0
        last: datetime | None = None
        for t in self.store.health_reboots():
            if now - t < timedelta(hours=24):
                recent += 1
            if last is None or t > last:
                last = t
        if recent >= self.cfg.health.max_reboots_per_day:
            return f"would reboot, but already rebooted {recent} times today; needs a person", False
        if last is not None and now - last < self.cfg.health.min_reboot_gap:
            return f"would reboot, but rebooted less than {format_duration(self.cfg.health.min_reboot_gap)} ago", False
        if self.cfg.dry_run:
            self.store.add_event(self.self_name, "dry-run", f"would reboot: {why}")
            return "dry run: would reboot now", True
        self.store.add_event(self.self_name, "reboot", f"rebooting: {why}")
        self.store.record_health_reboot(now)

        def go() -> None:
            err = self.reboot()
            if err:
                self.store.add_event(self.self_name, "reboot", f"clean reboot failed: {err}")

        self.spawn(go)
        return "rebooting", True

    def run(self, stop: threading.Event) -> None:
        if not self.cfg.features.health_reboot:
            self.set_note("health reboots off (features.health_reboot)")
            return
        every_loop(self.cfg.health.check_every, stop, lambda: self.step(self.run_checks()))


def clean_reboot() -> str | None:
    """Ask systemd to reboot. If the machine is still running three minutes
    later (systemd itself stuck), force one through the kernel: sync disks,
    remount read-only, reboot."""
    err = None
    try:
        p = subprocess.run(["systemctl", "reboot"], check=False)
        if p.returncode != 0:
            err = sysinfo.exec_error("systemctl", subprocess.CalledProcessError(p.returncode, "systemctl"))
    except OSError as e:
        err = sysinfo.exec_error("systemctl", e)
    time.sleep(180)
    for c in "sub":
        try:
            with open("/proc/sysrq-trigger", "w") as f:
                f.write(c)
        except OSError:
            pass
        time.sleep(2)
    return err
