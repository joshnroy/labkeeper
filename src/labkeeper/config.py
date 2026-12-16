"""The config file: /etc/labkeeper/config.yaml, the same file on every machine.

Decoding is strict: a key labkeeper doesn't know is an error, so a typo or an
old setting doesn't get ignored without a word. Scalars are read the way the Go
version (yaml.v3) read them, not as YAML 1.1: ``mac: 10:22:33:44:55:66``
stays a string, and only true/false (or yes/no/on/off for a switch) are
booleans.
"""

from __future__ import annotations

import base64
import dataclasses
import functools
import math
import re
import types
import typing
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import yaml
import yaml.composer
import yaml.nodes
import yaml.parser
import yaml.reader
import yaml.resolver
import yaml.scanner

from . import sysinfo
from .util import (LabkeeperError, format_duration, format_mac, host_only, join_host_port, os_error,
                   parse_duration, parse_ip, parse_mac, quote, split_host_port)

DEFAULT_CONFIG_PATH = "/etc/labkeeper/config.yaml"


def _y(name: str) -> dict[str, Any]:
    return {"yaml": name}


@dataclass
class Plug:
    """A smart plug that a machine's power cord goes through."""

    # Only "wiz" for now (WiZ plugs, local UDP API on port 38899).
    type: str = ""
    # The plug's IP address. Give it a fixed address in the router.
    address: str = ""


@dataclass
class Machine:
    name: str = ""
    # MAC of the wired card that Wake-on-LAN is set up on.
    mac: str = ""
    # Where this machine's agent answers: an IP or host name, optionally with :port.
    address: str = ""
    # Broadcast address of the machine's subnet, e.g. 192.168.0.255. Only
    # machines that share it can wake this machine, because routers drop
    # Wake-on-LAN broadcasts.
    broadcast: str = ""
    # Optional note shown on the status page (room, owner, ...).
    note: str = ""
    # Optional smart plug this machine is powered through. Used only when
    # features.power_cycle is on.
    plug: Plug | None = None


@dataclass
class Features:
    """Turns each part of labkeeper on or off. Every part works on its own."""

    # Wake machines that are off or asleep with Wake-on-LAN, and the Wake button.
    wake: bool = True
    # Keep the motherboard watchdog chip armed (resets a frozen kernel).
    watchdog: bool = True
    # Reboot this machine when SSH, starting programs or the disk keep failing.
    health_reboot: bool = True
    # Restart networking, then reboot, when this machine loses its network.
    network_recovery: bool = True
    # Power-cycle a stuck machine through its smart plug, and the Power cycle button.
    power_cycle: bool = False
    # Serve the status page. The API that machines use to talk to each other stays on either way.
    status_page: bool = True
    # Allow Pause, Resume, Wake and Power cycle from the status page with the
    # lab password. The labkeeper command works either way.
    buttons: bool = True
    # Post alerts to Slack (also needs alerts.slack_webhook_file).
    slack_alerts: bool = True
    # labkeeper setup: reboot 10 s after a kernel panic or hard lockup.
    panic_reboot: bool = True
    # labkeeper setup: stop the machine from ever sleeping.
    no_sleep: bool = True


def _td(**kw: float) -> Any:
    return field(default_factory=lambda: timedelta(**kw))


@dataclass
class PeerConfig:
    check_every: timedelta = _td(seconds=60)
    down_after: timedelta = _td(minutes=3)
    wake_backoff: list[timedelta] = field(default_factory=lambda: [
        timedelta(minutes=5), timedelta(minutes=10), timedelta(minutes=20), timedelta(minutes=40)])
    wake_max_interval: timedelta = _td(hours=1)
    escalate_after_wakes: int = 2
    probe_timeout: timedelta = _td(seconds=4)
    wol_port: int = 9


@dataclass
class HealthConfig:
    check_every: timedelta = _td(seconds=30)
    reboot_after: timedelta = _td(minutes=10)
    boot_grace: timedelta = _td(minutes=15)
    # Which checks count. Any of: sshd, fork, disk.
    checks: list[str] = field(default_factory=lambda: ["sshd", "fork", "disk"])
    # Address of the local SSH server for the sshd check.
    ssh_address: str = "127.0.0.1:22"
    # Never health-reboot more often than this.
    min_reboot_gap: timedelta = _td(hours=1)
    # Stop health reboots after this many in 24 hours (avoid a reboot loop).
    max_reboots_per_day: int = 3


@dataclass
class NetworkConfig:
    """Covers a machine that stays on but loses its network, so nobody can SSH
    in and the other machines see it as down. Wake-on-LAN can't help there."""

    check_every: timedelta = _td(seconds=30)
    # Tried by TCP after the gateway ping. The network counts as working when
    # the gateway, any of these, or any other lab machine answers, so an
    # outage beyond the router never restarts anything.
    targets: list[str] = field(default_factory=lambda: ["1.1.1.1:443", "8.8.8.8:53"])
    # Restart networking after this long with no network (0 = never). It
    # tries twice: at restart_after and at twice restart_after.
    restart_after: timedelta = _td(minutes=5)
    # Reboot after this long with no network (0 = never). The health limits
    # apply: not in the boot grace, not while paused, at most once per
    # min_reboot_gap and max_reboots_per_day.
    reboot_after: timedelta = _td(minutes=20)
    # "auto" restarts NetworkManager, else systemd-networkd, else runs
    # netplan apply. Anything else is run with sh -c.
    restart_command: str = "auto"


@dataclass
class WatchdogConfig:
    device: str = "/dev/watchdog0"
    timeout: timedelta = _td(minutes=5)
    # Kernel module for the chip. "auto" picks iTCO_wdt on Intel and
    # sp5100_tco on AMD. Ubuntu blocks these from loading at boot, so the
    # agent loads it by name when it starts.
    module: str = "auto"


@dataclass
class PowerConfig:
    """Power-cycling through smart plugs. Used only when features.power_cycle
    is on, and only for machines with a plug."""

    # Cycle a machine that answers ping but nothing else for this long. Its
    # own watchdog and health reboot should have acted well before.
    not_responding_after: timedelta = _td(minutes=20)
    # Cycle a machine that is still off after this many wakes.
    after_wakes: int = 3
    # When features.wake is off: cycle a machine that has been down this long.
    down_after: timedelta = _td(minutes=30)
    # How long the plug stays off, so the power supply fully drains.
    off_for: timedelta = _td(seconds=15)
    # At most one automatic cycle per machine in this long.
    min_gap: timedelta = _td(hours=1)
    # Stop automatic cycles of a machine after this many in 24 hours.
    max_per_day: int = 3
    # How long to wait for the plug to answer each command.
    timeout: timedelta = _td(seconds=3)


@dataclass
class AlertConfig:
    # File holding a Slack incoming-webhook URL. Empty means no Slack alerts.
    slack_webhook_file: str = ""


@dataclass
class Config:
    lab: str = "lab"
    listen: str = ":7171"
    # If set, overrides which machine in the list this one is. Otherwise the
    # agent matches its own network cards' MACs.
    self_name: str = field(default="", metadata=_y("self"))
    # In dry run the agent watches and logs what it would do, but sends no
    # automatic wakes and never reboots. A wake you press by hand still goes.
    dry_run: bool = True
    # Shared secret, the same file on every machine (0600, root only).
    secret_file: str = "/etc/labkeeper/secret"
    # Password for Pause/Resume/Wake on the status page.
    ui_password_file: str = "/etc/labkeeper/ui-password"
    state_dir: str = "/var/lib/labkeeper"

    machines: list[Machine] = field(default_factory=list)
    features: Features = field(default_factory=Features)
    peer: PeerConfig = field(default_factory=PeerConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    watchdog: WatchdogConfig = field(default_factory=WatchdogConfig)
    power: PowerConfig = field(default_factory=PowerConfig)
    alerts: AlertConfig = field(default_factory=AlertConfig)

    def validate(self) -> None:
        """Check the config and normalise it (MACs lower case, machines sorted by name)."""
        if not self.machines:
            raise ConfigError("no machines listed")
        seen: set[str] = set()
        for i, m in enumerate(self.machines):
            if m.name == "":
                raise ConfigError(f"machine {i + 1} has no name")
            if m.name in seen:
                raise ConfigError(f"machine {quote(m.name)} is listed twice")
            seen.add(m.name)
            hw = parse_mac(m.mac)
            if hw is None or len(hw) != 6:
                raise ConfigError(f"machine {quote(m.name)}: bad mac {quote(m.mac)}")
            m.mac = format_mac(hw)
            if m.address == "":
                raise ConfigError(f"machine {quote(m.name)}: no address")
            if parse_ip(m.broadcast) is None:
                raise ConfigError(f"machine {quote(m.name)}: bad broadcast {quote(m.broadcast)}")
            if m.plug is not None:
                if m.plug.type == "":
                    m.plug.type = "wiz"
                if m.plug.type != "wiz":
                    raise ConfigError(f"machine {quote(m.name)}: plug type {quote(m.plug.type)} isn't supported (only wiz)")
                if parse_ip(host_only(m.plug.address)) is None:
                    raise ConfigError(f"machine {quote(m.name)}: plug address {quote(m.plug.address)} should be an IP "
                                      "address (give the plug a fixed address in the router)")
        self.machines.sort(key=lambda m: m.name.encode("utf-8"))
        if not self.peer.wake_backoff:
            raise ConfigError("peer.wake_backoff is empty")
        for ch in self.health.checks:
            if ch not in ("sshd", "fork", "disk"):
                raise ConfigError(f"unknown health check {quote(ch)}")
        if self.features.network_recovery and self.network.check_every <= timedelta(0):
            raise ConfigError("network.check_every must be above 0")
        r, b = self.network.restart_after, self.network.reboot_after
        if r > timedelta(0) and b > timedelta(0) and b <= 2 * r:
            raise ConfigError(f"network.reboot_after ({format_duration(b)}) should be more than twice "
                              f"network.restart_after ({format_duration(r)}), so both restarts get a chance")
        if self.features.power_cycle:
            if self.power.off_for < timedelta(seconds=5):
                raise ConfigError("power.off_for should be at least 5s so the power supply fully resets")
            if self.power.max_per_day < 1:
                raise ConfigError("power.max_per_day must be at least 1")

    def plug_count(self) -> int:
        """How many machines have a smart plug listed."""
        return sum(1 for m in self.machines if m.plug is not None)

    def machine(self, name: str) -> Machine | None:
        for m in self.machines:
            if m.name == name:
                return m
        return None

    def listen_port(self) -> str:
        try:
            port = split_host_port(self.listen)[1]
        except ValueError:
            port = ""
        return port or "7171"

    def agent_url(self, m: Machine) -> str:
        """The base URL of a machine's agent."""
        addr = m.address
        try:
            split_host_port(addr)
        except ValueError:
            addr = join_host_port(addr, self.listen_port())
        return "http://" + addr

    def detect_self(self, macs: list[str] | None = None) -> str:
        """Which configured machine this host is, by self: or by MAC."""
        if self.self_name:
            if self.machine(self.self_name) is None:
                raise ConfigError(f"self {quote(self.self_name)} is not in the machine list")
            return self.self_name
        if macs is None:
            macs = sysinfo.interface_macs()
        for m in self.machines:
            for mac in macs:
                if m.mac.lower() == mac.lower():
                    return m.name
        raise ConfigError(f"none of this host's MACs ({', '.join(macs)}) is in the machine list; "
                          "set self: in the config")


class ConfigError(LabkeeperError):
    pass


def default_config() -> Config:
    return Config()


_FEATURE_ORDER = ["wake", "watchdog", "health_reboot", "network_recovery", "power_cycle", "status_page",
                  "buttons", "slack_alerts", "panic_reboot", "no_sleep"]


def feature_summary(f: Features) -> str:
    """Which parts are on, for logs and labkeeper check."""
    on = [n for n in _FEATURE_ORDER if getattr(f, n)]
    off = [n for n in _FEATURE_ORDER if not getattr(f, n)]
    s = "on: " + ", ".join(on)
    if off:
        s += "; off: " + ", ".join(off)
    return s


def load_config(path: str) -> Config:
    c = default_config()
    try:
        with open(path, "rb") as f:
            b = f.read()
    except OSError as e:
        raise ConfigError(os_error("open", path, e)) from None
    try:
        decode_strict(b, c)
        c.validate()
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None
    return c


def decode_strict(b: bytes | str, c: Config) -> None:
    """Decode YAML into c, rejecting keys labkeeper doesn't know."""
    try:
        _decode(b, c)
    except ConfigError as e:
        if "field enabled not found" in str(e):
            raise ConfigError(f"{e} (since 0.2, turn parts on and off under features: instead of enabled:)") from None
        raise


# --- YAML decoding, the way yaml.v3 does it ---------------------------------

_PLAIN = "?plain"  # tag given to untagged plain scalars, resolved below
_STR = "tag:yaml.org,2002:str"


class _Resolver(yaml.resolver.BaseResolver):
    """Leaves plain scalars unresolved so they can be read the yaml.v3 way."""

    def resolve(self, kind: Any, value: Any, implicit: Any) -> str:
        if kind is yaml.nodes.ScalarNode:
            return _PLAIN if implicit[0] else _STR
        return super().resolve(kind, value, implicit)


class _NodeLoader(yaml.reader.Reader, yaml.scanner.Scanner, yaml.parser.Parser, yaml.composer.Composer, _Resolver):
    def __init__(self, stream: Any) -> None:
        yaml.reader.Reader.__init__(self, stream)
        yaml.scanner.Scanner.__init__(self)
        yaml.parser.Parser.__init__(self)
        yaml.composer.Composer.__init__(self)
        _Resolver.__init__(self)

    def scan_to_next_token(self) -> None:
        # Like PyYAML's, but tabs count as spaces where libyaml (and so Go's
        # yaml.v3) allows them: in flow context, and where no simple key may start.
        if self.index == 0 and self.peek() == "\uFEFF":
            self.forward()
        while True:
            while self.peek() == " " or ((self.flow_level or not self.allow_simple_key) and self.peek() == "\t"):
                self.forward()
            if self.peek() == "#":
                while self.peek() not in "\0\r\n\x85\u2028\u2029":
                    self.forward()
            if self.scan_line_break():
                if not self.flow_level:
                    self.allow_simple_key = True
            else:
                return


_NULLS = {"", "~", "null", "Null", "NULL"}
_BOOLS = {"true": True, "True": True, "TRUE": True, "false": False, "False": False, "FALSE": False}
_YAML_FLOAT = re.compile(r"[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?")
_GO_INT = re.compile(r"([+-]?)(0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[bB][01]+|0[0-7]*|[1-9][0-9]*)")
_INT64_MIN, _INT64_MAX = -(1 << 63), (1 << 63) - 1
_TIMESTAMP = re.compile(r"\d{4}-\d{1,2}-\d{1,2}([Tt ]\d{1,2}:\d{1,2}:\d{1,2}(\.\d+)?(Z|[+-]\d{2}:\d{2})?)?")

_BOOL_WORDS = {"y": True, "Y": True, "yes": True, "Yes": True, "YES": True, "on": True, "On": True, "ON": True,
               "n": False, "N": False, "no": False, "No": False, "NO": False, "off": False, "Off": False, "OFF": False}


def _go_parse_int(s: str) -> int | None:
    m = _GO_INT.fullmatch(s)
    if not m:
        return None
    sign, digits = m.groups()
    if digits[:2] in ("0x", "0X"):
        v = int(digits[2:], 16)
    elif digits[:2] in ("0o", "0O"):
        v = int(digits[2:], 8)
    elif digits[:2] in ("0b", "0B"):
        v = int(digits[2:], 2)
    elif len(digits) > 1 and digits[0] == "0":
        v = int(digits[1:], 8)
    else:
        v = int(digits)
    v = -v if sign == "-" else v
    if _INT64_MIN <= v <= _INT64_MAX:
        return v
    if sign == "" and v < 1 << 64:  # strconv.ParseUint
        return v
    return None


def _resolve_plain(value: str) -> tuple[str, Any]:
    """The tag and value yaml.v3 gives a plain (unquoted, untagged) scalar."""
    if value in _NULLS:
        return "!!null", None
    if value in _BOOLS:
        return "!!bool", _BOOLS[value]
    if value in (".nan", ".NaN", ".NAN"):
        return "!!float", math.nan
    if value in (".inf", ".Inf", ".INF", "+.inf", "+.Inf", "+.INF"):
        return "!!float", math.inf
    if value in ("-.inf", "-.Inf", "-.INF"):
        return "!!float", -math.inf
    if value == "<<":
        return "!!merge", value
    c = value[0]
    if c == ".":
        if _YAML_FLOAT.fullmatch(value):
            return "!!float", float(value)
    elif c in "+-0123456789":
        if _TIMESTAMP.fullmatch(value):
            return "!!timestamp", value
        plain = value.replace("_", "")
        iv = _go_parse_int(plain)
        if iv is not None:
            return "!!int", iv
        if _YAML_FLOAT.fullmatch(plain):
            return "!!float", float(plain)
    return "!!str", value


def _short_tag(tag: str) -> str:
    prefix = "tag:yaml.org,2002:"
    return "!!" + tag[len(prefix):] if tag.startswith(prefix) else tag


class _Abort(Exception):
    """An error that stops decoding at once (yaml.v3's fail)."""


class _Keep:
    """Returned when a value leaves its field as it was (a null)."""


_KEEP = _Keep()


@dataclass
class _Decoder:
    errors: list[str] = field(default_factory=list)

    def scalar(self, n: yaml.nodes.ScalarNode) -> tuple[str, Any]:
        if n.tag == _STR:
            return "!!str", n.value
        if n.tag == _PLAIN:
            return _resolve_plain(n.value)
        short = _short_tag(n.tag)
        if short in ("!!bool", "!!int", "!!float", "!!null", "!!timestamp"):
            rtag, v = _resolve_plain(n.value)
            if rtag == short:
                return rtag, v
            if short == "!!float" and rtag == "!!int":
                return short, float(v)
            raise _Abort(f"yaml: cannot decode {rtag} `{n.value}` as a {short}")
        if short == "!!binary":
            try:
                return short, base64.b64decode(n.value, validate=False).decode("utf-8", "replace")
            except ValueError:
                raise _Abort("yaml: !!binary value contains invalid base64 data") from None
        return short, n.value

    def tag_of(self, n: yaml.nodes.Node) -> str:
        if isinstance(n, yaml.nodes.ScalarNode):
            return self.scalar(n)[0]
        return "!!seq" if isinstance(n, yaml.nodes.SequenceNode) else "!!map"

    def is_null(self, n: yaml.nodes.Node) -> bool:
        return isinstance(n, yaml.nodes.ScalarNode) and self.scalar(n)[0] == "!!null"

    def terror(self, n: yaml.nodes.Node, tp: Any) -> None:
        tag = self.tag_of(n)
        value = ""
        if tag not in ("!!seq", "!!map"):
            v = n.value
            value = f" `{v[:7]}...`" if len(v) > 10 else f" `{v}`"
        self.errors.append(f"line {n.start_mark.line + 1}: cannot unmarshal {tag}{value} into {_type_name(tp)}")

    def decode(self, n: yaml.nodes.Node, tp: Any, current: Any = None) -> Any:
        """Decode node n as type tp. current is the value it replaces (for structs).

        Returns _KEEP for a null or a value that couldn't be decoded.
        """
        if _is_optional(tp):
            if self.is_null(n):
                return None
            inner = [a for a in typing.get_args(tp) if a is not type(None)][0]
            return self.decode(n, inner, inner())
        if tp is timedelta:
            if self.is_null(n):
                return _KEEP
            raw = n.value if isinstance(n, yaml.nodes.ScalarNode) else ""
            try:
                return parse_duration(raw)
            except ValueError as e:
                raise _Abort(f"bad duration {quote(raw)}: {e}") from None
        if dataclasses.is_dataclass(tp):
            if isinstance(n, yaml.nodes.MappingNode):
                obj = current if current is not None else tp()
                self.mapping(n, obj)
                return obj
            if not self.is_null(n):
                self.terror(n, tp)
            return _KEEP
        if typing.get_origin(tp) is list:
            if isinstance(n, yaml.nodes.SequenceNode):
                (et,) = typing.get_args(tp)
                out = []
                for item in n.value:
                    v = self.decode(item, et, et() if dataclasses.is_dataclass(et) else None)
                    if v is not _KEEP:
                        out.append(v)
                return out
            if self.is_null(n):
                return []
            self.terror(n, tp)
            return _KEEP
        if not isinstance(n, yaml.nodes.ScalarNode):
            self.terror(n, tp)
            return _KEEP
        tag, v = self.scalar(n)
        if tag == "!!null":
            return _KEEP
        if tp is str:
            return v if tag == "!!binary" else n.value
        if tp is bool:
            if isinstance(v, bool):
                return v
            if isinstance(v, str) and tag != "!!timestamp" and v in _BOOL_WORDS:
                return _BOOL_WORDS[v]
        elif tp is int:
            if isinstance(v, int) and not isinstance(v, bool) and tag == "!!int" and v <= _INT64_MAX:
                return v
            if isinstance(v, float) and math.isfinite(v) and _INT64_MIN <= v <= _INT64_MAX:
                return int(v)
        self.terror(n, tp)
        return _KEEP

    def mapping(self, n: yaml.nodes.MappingNode, obj: Any, merged: set[str] | None = None) -> None:
        cls = type(obj)
        hints = _hints(cls)
        by_key = {f.metadata.get("yaml", f.name): f for f in dataclasses.fields(cls)}
        done: set[str] = set()
        merge_node = None
        # yaml.v3 rejects a mapping that repeats a key, before looking at its fields.
        dups = []
        for i, (ki, _) in enumerate(n.value):
            for kj, _ in n.value[i + 1:]:
                if type(ki) is type(kj) and _raw(ki) == _raw(kj):
                    dups.append(f"line {kj.start_mark.line + 1}: mapping key {quote(_raw(kj))} "
                                f"already defined at line {ki.start_mark.line + 1}")
        if dups:
            self.errors.extend(dups)
            return
        for k, v in n.value:
            if isinstance(k, yaml.nodes.ScalarNode) and (
                    (k.tag == _PLAIN and k.value == "<<") or _short_tag(k.tag) == "!!merge"):
                merge_node = v
                continue
            if not isinstance(k, yaml.nodes.ScalarNode):
                self.terror(k, str)
                continue
            if self.is_null(k):
                continue
            name = k.value
            if merged is not None:
                if name in merged:
                    continue
                merged.add(name)
            f = by_key.get(name)
            if f is None:
                self.errors.append(f"line {k.start_mark.line + 1}: field {name} not found in type main.{cls.__name__}")
                continue
            if name in done:
                self.errors.append(f"line {k.start_mark.line + 1}: field {name} already set in type main.{cls.__name__}")
                continue
            done.add(name)
            val = self.decode(v, hints[f.name], getattr(obj, f.name))
            if val is not _KEEP:
                setattr(obj, f.name, val)
        if merge_node is not None:
            self.merge(n, merge_node, obj, merged)

    def merge(self, parent: yaml.nodes.MappingNode, m: yaml.nodes.Node, obj: Any, merged: set[str] | None) -> None:
        if merged is None:
            merged = set()
            for k, _ in parent.value:
                if isinstance(k, yaml.nodes.ScalarNode) and not self.is_null(k):
                    merged.add(k.value)
        want_map = "yaml: map merge requires map or sequence of maps as the value"
        if isinstance(m, yaml.nodes.MappingNode):
            self.mapping(m, obj, merged)
        elif isinstance(m, yaml.nodes.SequenceNode):
            for item in m.value:
                if not isinstance(item, yaml.nodes.MappingNode):
                    raise _Abort(want_map)
                self.mapping(item, obj, merged)
        else:
            raise _Abort(want_map)


@functools.lru_cache(maxsize=None)
def _hints(cls: type) -> dict[str, Any]:
    return typing.get_type_hints(cls)


def _is_optional(tp: Any) -> bool:
    return typing.get_origin(tp) is typing.Union or isinstance(tp, types.UnionType)


def _type_name(tp: Any) -> str:
    if tp is str:
        return "string"
    if tp is int:
        return "int"
    if tp is bool:
        return "bool"
    if tp is timedelta:
        return "Duration"
    if typing.get_origin(tp) is list:
        return "[]" + _type_name(typing.get_args(tp)[0])
    if dataclasses.is_dataclass(tp):
        return "main." + tp.__name__
    return getattr(tp, "__name__", str(tp))


def _raw(n: yaml.nodes.Node) -> str:
    """A node's value as yaml.v3 compares keys: the text of a scalar, "" otherwise."""
    return n.value if isinstance(n, yaml.nodes.ScalarNode) else ""


def _decode(b: bytes | str, c: Config) -> None:
    loader = _NodeLoader(b)
    try:
        try:
            node = loader.get_node() if loader.check_node() else None
        except yaml.MarkedYAMLError as e:
            mark = e.problem_mark or e.context_mark
            where = f"line {mark.line + 1}: " if mark else ""
            why = re.sub(r"^found character .* that cannot start any token$", "found character that cannot start any token",
                         str(e.problem or e.context))
            raise ConfigError(f"yaml: {where}{why}") from None
        except yaml.YAMLError as e:
            raise ConfigError(f"yaml: {e}") from None
    finally:
        loader.dispose()
    if node is None:
        return  # an empty file keeps every default
    d = _Decoder()
    try:
        d.decode(node, Config, c)
    except _Abort as e:
        raise ConfigError(str(e)) from None
    except RecursionError:
        raise ConfigError("yaml: document contains excessive aliasing") from None
    if d.errors:
        raise ConfigError("yaml: unmarshal errors:\n  " + "\n  ".join(d.errors))
