"""Small helpers that keep labkeeper's behaviour the same as the Go version.

labkeeper was first written in Go. Its config files, its JSON on the wire and
its messages (durations like ``1h0m0s``, times like ``2026-12-14T12:00:00Z``)
follow Go's formats, so peers, the status page and people reading the logs see
the same thing whichever version a machine runs.
"""

from __future__ import annotations

import dataclasses
import functools
import ipaddress
import math
import re
import threading
import time
import types
import typing
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

UTC = timezone.utc
# Go's zero time.Time, which is what a missing time decodes to.
ZERO_TIME = datetime(1, 1, 1, tzinfo=UTC)

NANOSECOND = 1
MICROSECOND = 1000
MILLISECOND = 1000 * MICROSECOND
SECOND = 1000 * MILLISECOND
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE


class LabkeeperError(Exception):
    """An error meant for the person running labkeeper; printed as is."""


# --- background work ---------------------------------------------------------

Spawn = Callable[[Callable[[], None]], None]


def spawn_thread(f: Callable[[], None]) -> None:
    """Run f in the background. Watchers take this as their spawn; tests
    swap in one that runs f at once."""
    threading.Thread(target=f, daemon=True).start()


def every_loop(every: timedelta, stop: threading.Event, f: Callable[[], None]) -> None:
    """Run f now and then every `every` until stop is set, like a Go ticker
    loop: ticks stay on their schedule, and a round that runs long is followed
    straight away by the next one."""
    period = max(every.total_seconds(), 0.001)
    start, k = time.monotonic(), 1
    while True:
        f()
        now = time.monotonic()
        nxt = start + k * period
        if nxt > now:
            if stop.wait(nxt - now):
                return
            k += 1
        else:
            if stop.is_set():
                return
            k = int((now - start) // period) + 1


# --- durations ---------------------------------------------------------------

_UNITS = {
    "ns": NANOSECOND,
    "us": MICROSECOND,
    "µs": MICROSECOND,  # micro sign
    "μs": MICROSECOND,  # Greek mu
    "ms": MILLISECOND,
    "s": SECOND,
    "m": MINUTE,
    "h": HOUR,
}


def td_to_ns(td: timedelta) -> int:
    return ((td.days * 86400 + td.seconds) * 1_000_000 + td.microseconds) * 1000


def ns_to_td(ns: int) -> timedelta:
    us = abs(ns) // 1000
    return timedelta(microseconds=us if ns >= 0 else -us)


def _time_quote(s: str) -> str:
    """Go's time.quote, used in duration parse errors."""
    out = ['"']
    for ch in s:
        if ord(ch) >= 0x80 or ch < " ":
            out.extend(f"\\x{b:02x}" for b in ch.encode("utf-8", "surrogatepass"))
        else:
            if ch in '"\\':
                out.append("\\")
            out.append(ch)
    out.append('"')
    return "".join(out)


def parse_duration(s: str) -> timedelta:
    """Parse a duration like Go's time.ParseDuration ("90s", "1h30m", "1.5h").

    Raises ValueError with Go's message.
    """
    orig = s
    neg = False
    if s and s[0] in "+-":
        neg = s[0] == "-"
        s = s[1:]
    if s == "0":
        return timedelta(0)
    invalid = ValueError("time: invalid duration " + _time_quote(orig))
    if s == "":
        raise invalid
    total = 0
    while s:
        if not (s[0] == "." or "0" <= s[0] <= "9"):
            raise invalid
        i = 0
        while i < len(s) and "0" <= s[i] <= "9":
            i += 1
        pre = i > 0
        v = int(s[:i]) if pre else 0
        s = s[i:]
        frac, scale, post = 0, 1.0, False
        if s and s[0] == ".":
            s = s[1:]
            i = 0
            overflow = False
            while i < len(s) and "0" <= s[i] <= "9":
                if not overflow:
                    if frac > (1 << 63) // 10:
                        overflow = True
                    else:
                        frac = frac * 10 + int(s[i])
                        scale *= 10
                i += 1
            post = i > 0
            s = s[i:]
        if not pre and not post:
            raise invalid
        i = 0
        while i < len(s) and not (s[i] == "." or "0" <= s[i] <= "9"):
            i += 1
        if i == 0:
            raise ValueError("time: missing unit in duration " + _time_quote(orig))
        u, s = s[:i], s[i:]
        if u not in _UNITS:
            raise ValueError(f"time: unknown unit {_time_quote(u)} in duration {_time_quote(orig)}")
        unit = _UNITS[u]
        if v > (1 << 63) // unit:
            raise invalid
        v *= unit
        if frac > 0:
            v += int(float(frac) * (float(unit) / scale))
            if v > 1 << 63:
                raise invalid
        total += v
        if total > 1 << 63:
            raise invalid
    if not neg and total > (1 << 63) - 1:
        raise invalid
    return ns_to_td(-total if neg else total)


def _fmt_frac(v: int, prec: int) -> tuple[str, int]:
    digits = []
    printed = False
    for _ in range(prec):
        d = v % 10
        printed = printed or d != 0
        if printed:
            digits.append(str(d))
        v //= 10
    frac = "." + "".join(reversed(digits)) if printed else ""
    return frac, v


def format_duration(d: timedelta | int) -> str:
    """Format a duration like Go's time.Duration.String ("1h0m0s", "15s")."""
    ns = d if isinstance(d, int) else td_to_ns(d)
    neg, u = ns < 0, abs(ns)
    if u < SECOND:
        if u == 0:
            return "0s"
        if u < MICROSECOND:
            s = f"{u}ns"
        elif u < MILLISECOND:
            frac, whole = _fmt_frac(u, 3)
            s = f"{whole}{frac}µs"
        else:
            frac, whole = _fmt_frac(u, 6)
            s = f"{whole}{frac}ms"
    else:
        frac, secs = _fmt_frac(u, 9)
        s = f"{secs % 60}{frac}s"
        mins = secs // 60
        if mins > 0:
            s = f"{mins % 60}m" + s
            hours = mins // 60
            if hours > 0:
                s = f"{hours}h" + s
    return "-" + s if neg else s


def round_duration(d: timedelta, unit: timedelta) -> timedelta:
    """Go's Duration.Round: round half away from zero to a multiple of unit."""
    dn, m = td_to_ns(d), td_to_ns(unit)
    if m <= 0:
        return d
    r = abs(dn) % m
    if dn < 0:
        if r + r < m:
            return ns_to_td(dn + r)
        return ns_to_td(dn - m + r)
    if r + r < m:
        return ns_to_td(dn - r)
    return ns_to_td(dn + m - r)


def fmt_round(d: timedelta, unit: timedelta) -> str:
    return format_duration(round_duration(d, unit))


# --- times -------------------------------------------------------------------

_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def utcnow() -> datetime:
    return datetime.now(UTC)


def fmt_time(t: datetime) -> str:
    """RFC 3339 with fractional seconds, as Go's encoding/json writes times."""
    s = f"{t.year:04d}-{t.month:02d}-{t.day:02d}T{t.hour:02d}:{t.minute:02d}:{t.second:02d}"
    if t.microsecond:
        s += "." + f"{t.microsecond:06d}".rstrip("0")
    off = t.utcoffset()
    if off is None or off == timedelta(0):
        return s + "Z"
    mins = int(off.total_seconds()) // 60
    sign = "+" if mins >= 0 else "-"
    mins = abs(mins)
    return f"{s}{sign}{mins // 60:02d}:{mins % 60:02d}"


_RFC3339 = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(\.\d{1,9})?([Zz]|[+-]\d{2}:\d{2})"
)


def parse_time(s: str) -> datetime:
    """Parse an RFC 3339 time (up to nanoseconds, as Go writes them) into UTC."""
    m = _RFC3339.fullmatch(s)
    if not m:
        raise ValueError(f"parsing time {s!r} as RFC 3339: bad format")
    y, mo, d, h, mi, sec = (int(m.group(i)) for i in range(1, 7))
    us = int((m.group(7) or ".0")[1:].ljust(6, "0")[:6])
    z = m.group(8)
    tz = UTC
    if z not in ("Z", "z"):
        sign = 1 if z[0] == "+" else -1
        tz = timezone(sign * timedelta(hours=int(z[1:3]), minutes=int(z[4:6])))
    try:
        return datetime(y, mo, d, h, mi, sec, us, tzinfo=tz).astimezone(UTC)
    except (ValueError, OverflowError) as e:
        raise ValueError(f"parsing time {s!r}: {e}") from None


def local(t: datetime) -> datetime:
    try:
        return t.astimezone()
    except (ValueError, OverflowError, OSError):
        return t


def fmt_local_day_time(t: datetime) -> str:
    """Go layout "Mon Jan 2 15:04" in local time."""
    t = local(t)
    return f"{_DAYS[t.weekday()]} {_MONTHS[t.month - 1]} {t.day} {t.hour:02d}:{t.minute:02d}"


def fmt_local_date_time(t: datetime) -> str:
    """Go layout "Jan 2 15:04" in local time."""
    t = local(t)
    return f"{_MONTHS[t.month - 1]} {t.day} {t.hour:02d}:{t.minute:02d}"


def fmt_local_clock(t: datetime) -> str:
    """Go layout "15:04" in local time."""
    t = local(t)
    return f"{t.hour:02d}:{t.minute:02d}"


# --- strings and errors ------------------------------------------------------

_ESCAPES = {"\a": "\\a", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\v": "\\v",
            '"': '\\"', "\\": "\\\\"}


def quote(s: str) -> str:
    """Go's %q for a string."""
    out = ['"']
    for ch in s:
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ch < " " or ch == "\x7f":
            out.append(f"\\x{ord(ch):02x}")
        elif not ch.isprintable() and ch != " ":
            o = ord(ch)
            out.append(f"\\u{o:04x}" if o < 0x10000 else f"\\U{o:08x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def go_value(v: Any) -> str:
    """Go's %v for a value decoded from JSON."""
    if v is None:
        return "<nil>"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        if v.is_integer() and abs(v) < 1e21:
            return str(int(v))
        return repr(v)
    if isinstance(v, list):
        return "[" + " ".join(go_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "map[" + " ".join(f"{k}:{go_value(v[k])}" for k in sorted(v)) + "]"
    return str(v)


def os_error(op: str, path: str, e: OSError) -> str:
    """An OSError in Go's words: "open /etc/x: no such file or directory"."""
    msg = e.strerror or str(e)
    return f"{op} {path}: {msg[:1].lower() + msg[1:]}"


def errno_text(e: OSError) -> str:
    msg = e.strerror or str(e)
    return msg[:1].lower() + msg[1:]


def trim_bytes(b: bytes, limit: int) -> str:
    """Cut a string to limit bytes, as Go's s[:n] does, then make it valid UTF-8."""
    return b[:limit].decode("utf-8", "replace")


# --- addresses ---------------------------------------------------------------

def split_host_port(hostport: str) -> tuple[str, str]:
    """Go's net.SplitHostPort. Raises ValueError when there is no port."""
    def err(why: str) -> ValueError:
        return ValueError(f"address {hostport}: {why}")

    if hostport.startswith("["):
        end = hostport.find("]")
        if end < 0:
            raise err("missing ']' in address")
        rest = hostport[end + 1:]
        if rest == "":
            raise err("missing port in address")
        if rest[0] != ":":
            raise err("missing port in address" if "]" not in rest else "unexpected ']' in address")
        host, port = hostport[1:end], rest[1:]
        if "[" in host:
            raise err("unexpected '[' in address")
    else:
        i = hostport.rfind(":")
        if i < 0:
            raise err("missing port in address")
        host, port = hostport[:i], hostport[i + 1:]
        if ":" in host:
            raise err("too many colons in address")
        if "[" in host:
            raise err("unexpected '[' in address")
        if "]" in host:
            raise err("unexpected ']' in address")
    if "[" in port:
        raise err("unexpected '[' in address")
    if "]" in port:
        raise err("unexpected ']' in address")
    return host, port


def join_host_port(host: str, port: str) -> str:
    if ":" in host:
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def host_port(addr: str, port: str) -> str:
    """addr with its port replaced by (or set to) port."""
    try:
        h, _ = split_host_port(addr)
        return join_host_port(h, port)
    except ValueError:
        return join_host_port(addr, port)


def host_only(addr: str) -> str:
    try:
        return split_host_port(addr)[0]
    except ValueError:
        return addr


def parse_ip(s: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Go's net.ParseIP: a bare IPv4 or IPv6 address, no zone, else None."""
    if not s or "%" in s:
        return None
    try:
        return ipaddress.ip_address(s)
    except ValueError:
        return None


def _hex2(s: str) -> int | None:
    if len(s) == 2 and all(c in "0123456789abcdefABCDEF" for c in s):
        return int(s, 16)
    return None


def parse_mac(s: str) -> bytes | None:
    """Go's net.ParseMAC (colon, dash or dot form). None when it isn't one."""
    if len(s) < 14:
        return None
    out = bytearray()
    if s[2] in ":-":
        sep = s[2]
        if (len(s) + 1) % 3 != 0:
            return None
        n = (len(s) + 1) // 3
        if n not in (6, 8, 20):
            return None
        for i in range(n):
            x = i * 3
            v = _hex2(s[x:x + 2])
            if v is None or (i < n - 1 and s[x + 2] != sep):
                return None
            out.append(v)
    elif s[4] == ".":
        if (len(s) + 1) % 5 != 0:
            return None
        n = 2 * (len(s) + 1) // 5
        if n not in (6, 8, 20):
            return None
        for i in range(0, n, 2):
            x = i // 2 * 5
            a, b = _hex2(s[x:x + 2]), _hex2(s[x + 2:x + 4])
            if a is None or b is None or (i < n - 2 and s[x + 4] != "."):
                return None
            out += bytes([a, b])
    else:
        return None
    return bytes(out)


def format_mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


# --- HTTP without proxies ----------------------------------------------------

# Machines talk to each other on the LAN (or Tailscale) and to the agent on
# 127.0.0.1; a proxy from the environment would only get in the way.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_open(req: urllib.request.Request | str, timeout: float):
    """Open a URL directly (no proxy). Raises urllib.error.HTTPError for non-2xx."""
    return _DIRECT.open(req, timeout=timeout)


# --- JSON <-> dataclasses ----------------------------------------------------

def jf(name: str | None = None, *, omitempty: bool = False, nullempty: bool = False) -> dict[str, Any]:
    """Field metadata for JSON names. nullempty writes an empty list as null, like a Go nil slice."""
    return {"json": name, "omitempty": omitempty, "nullempty": nullempty}


def _is_empty(v: Any) -> bool:
    return v is None or v is False or v == 0 or v == "" or v == [] or v == {}


def to_json(obj: Any) -> Any:
    """Turn a dataclass (or a value inside one) into JSON-ready data, Go style."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        out: dict[str, Any] = {}
        for f in dataclasses.fields(obj):
            md = f.metadata
            name = md.get("json") or f.name
            v = getattr(obj, f.name)
            if md.get("omitempty") and not isinstance(v, datetime) and _is_empty(v):
                continue
            if md.get("nullempty") and not v:
                out[name] = None
                continue
            out[name] = to_json(v)
        return out
    if isinstance(obj, datetime):
        return fmt_time(obj)
    if isinstance(obj, (list, tuple)):
        return [to_json(x) for x in obj]
    if isinstance(obj, dict):
        return {k: to_json(obj[k]) for k in sorted(obj)}
    return obj


@functools.lru_cache(maxsize=None)
def _hints(cls: type) -> dict[str, Any]:
    return typing.get_type_hints(cls)


def _is_union(tp: Any) -> bool:
    return typing.get_origin(tp) is typing.Union or isinstance(tp, types.UnionType)


def from_json(tp: Any, data: Any, where: str = "value") -> Any:
    """Build a value of type tp from decoded JSON, as Go's encoding/json would.

    Unknown keys are ignored, missing keys keep their defaults, keys match
    case-insensitively, and a value of the wrong type raises ValueError.
    """
    if tp is Any:
        return data
    if _is_union(tp):
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        if data is None:
            return None
        return from_json(args[0], data, where)
    origin = typing.get_origin(tp)
    if dataclasses.is_dataclass(tp):
        obj = tp()
        if data is None:
            return obj
        if not isinstance(data, dict):
            raise ValueError(f"cannot unmarshal {_json_kind(data)} into {where} of type {tp.__name__}")
        hints = _hints(tp)
        exact: dict[str, dataclasses.Field[Any]] = {}
        folded: dict[str, dataclasses.Field[Any]] = {}
        for f in dataclasses.fields(tp):
            name = f.metadata.get("json") or f.name
            exact[name] = f
            folded.setdefault(name.casefold(), f)
        for k, v in data.items():
            f = exact.get(k) or folded.get(k.casefold())
            if f is None:
                continue
            ftp = hints[f.name]
            if v is None:
                if _is_union(ftp):
                    setattr(obj, f.name, None)
                elif typing.get_origin(ftp) is list:
                    setattr(obj, f.name, [])
                elif typing.get_origin(ftp) is dict:
                    setattr(obj, f.name, {})
                continue
            setattr(obj, f.name, from_json(ftp, v, f"{tp.__name__}.{f.metadata.get('json') or f.name}"))
        return obj
    if origin is list:
        if data is None:
            return []
        if not isinstance(data, list):
            raise ValueError(f"cannot unmarshal {_json_kind(data)} into {where}")
        (et,) = typing.get_args(tp)
        return [from_json(et, x, where) for x in data]
    if origin is dict:
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"cannot unmarshal {_json_kind(data)} into {where}")
        _, vt = typing.get_args(tp)
        return {k: from_json(vt, v, where) for k, v in data.items()}
    if tp is datetime:
        if data is None:
            return ZERO_TIME
        if not isinstance(data, str):
            raise ValueError(f"cannot unmarshal {_json_kind(data)} into {where} of type time")
        return parse_time(data)
    if tp is bool:
        if not isinstance(data, bool):
            raise ValueError(f"cannot unmarshal {_json_kind(data)} into {where} of type bool")
        return data
    if tp is int:
        if isinstance(data, bool) or not isinstance(data, int):
            raise ValueError(f"cannot unmarshal {_json_kind(data)} into {where} of type int")
        return data
    if tp is float:
        if isinstance(data, bool) or not isinstance(data, (int, float)) or not math.isfinite(data):
            raise ValueError(f"cannot unmarshal {_json_kind(data)} into {where} of type float64")
        return float(data)
    if tp is str:
        if not isinstance(data, str):
            raise ValueError(f"cannot unmarshal {_json_kind(data)} into {where} of type string")
        return data
    raise TypeError(f"from_json: unsupported type {tp!r}")


def _json_kind(v: Any) -> str:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return "null"
