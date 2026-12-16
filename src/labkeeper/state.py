"""What labkeeper remembers across restarts (/var/lib/labkeeper/state.json),
and the states a machine can be in."""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime

from .util import ZERO_TIME, LabkeeperError, from_json, os_error, to_json, utcnow

log = logging.getLogger("labkeeper")

STATE_SELF = "self"
STATE_UP = "up"
STATE_AGENT_DOWN = "agent-down"  # SSH answers, labkeeper doesn't
STATE_NOT_RESPONDING = "not-responding"  # answers ping only: probably frozen
STATE_UNREACHABLE = "unreachable"  # nothing answers yet
STATE_DOWN = "down"  # nothing answered for down_after: off or asleep
STATE_UNKNOWN = "unknown"  # not probed yet

# States in which a machine answered something, so it is reachable.
REACHED_STATES = (STATE_UP, STATE_AGENT_DOWN, STATE_NOT_RESPONDING)


@dataclass
class Pause:
    """Stops wakes for a machine (and health reboots on it) until `until`.

    Every pause has an end time. A resume is stored as a pause whose `until`
    is the moment it was lifted, so the newest entry always wins when agents
    swap their tables.
    """

    machine: str = ""
    until: datetime = ZERO_TIME
    reason: str = ""
    by: str = ""
    set_at: datetime = ZERO_TIME

    def active(self, now: datetime) -> bool:
        return now < self.until


@dataclass
class Event:
    at: datetime = ZERO_TIME
    machine: str = ""
    kind: str = ""
    text: str = ""


@dataclass
class _Persisted:
    pauses: dict[str, Pause] = field(default_factory=dict)
    health_reboots: list[datetime] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)


MAX_EVENTS = 300


class Store:
    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self.path = path
        self._p = _Persisted()

    def _save_locked(self) -> None:
        b = json.dumps(to_json(self._p), indent=2).encode("utf-8")
        tmp = self.path + ".tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            with os.fdopen(fd, "wb") as f:
                f.write(b)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("saving state: %s", os_error("write", tmp, e))

    def merge_pause(self, p: Pause) -> bool:
        """Keep whichever entry was set last. True if it changed anything."""
        with self._lock:
            old = self._p.pauses.get(p.machine)
            if old is not None and not p.set_at > old.set_at:
                return False
            self._p.pauses[p.machine] = p
            self._save_locked()
            return True

    def pauses(self) -> dict[str, Pause]:
        with self._lock:
            return dict(self._p.pauses)

    def paused_until(self, machine: str, now: datetime) -> Pause | None:
        """The pause on machine if it is in force at now, else None."""
        with self._lock:
            p = self._p.pauses.get(machine)
            if p is None or not p.active(now):
                return None
            return p

    def add_event(self, machine: str, kind: str, text: str) -> None:
        e = Event(at=utcnow(), machine=machine, kind=kind, text=text)
        log.info("[%s] %s: %s", kind, machine, text)
        with self._lock:
            self._p.events.append(e)
            if len(self._p.events) > MAX_EVENTS:
                self._p.events = self._p.events[-MAX_EVENTS:]
            self._save_locked()

    def events(self) -> list[Event]:
        with self._lock:
            return list(self._p.events)

    def record_health_reboot(self, t: datetime) -> None:
        with self._lock:
            self._p.health_reboots.append(t)
            if len(self._p.health_reboots) > 20:
                self._p.health_reboots = self._p.health_reboots[-20:]
            self._save_locked()

    def health_reboots(self) -> list[datetime]:
        with self._lock:
            return list(self._p.health_reboots)


def open_store(directory: str) -> Store:
    try:
        os.makedirs(directory, 0o755, exist_ok=True)
    except OSError as e:
        raise LabkeeperError(os_error("mkdir", directory, e)) from None
    s = Store(os.path.join(directory, "state.json"))
    try:
        with open(s.path, "rb") as f:
            raw = f.read()
    except OSError:
        return s
    try:
        s._p = from_json(_Persisted, json.loads(raw))
    except (ValueError, TypeError) as e:
        log.warning("state file unreadable, starting fresh: %s", e)
        s._p = _Persisted()
    return s

