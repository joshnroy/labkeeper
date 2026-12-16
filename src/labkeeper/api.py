"""The HTTP side: the status page, the JSON API agents use to talk to each
other, and the signed write requests from the labkeeper command."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import posixpath
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import TYPE_CHECKING, Any, Callable

from . import VERSION
from .config import Features
from .monitor import PeerView, describe_pause
from .state import Event, Pause
from .util import (LabkeeperError, format_duration, from_json, http_open, jf, parse_duration, quote,
                   split_host_port, to_json, trim_bytes, utcnow)

if TYPE_CHECKING:
    from .config import Config
    from .monitor import Monitor
    from .state import Store

log = logging.getLogger("labkeeper")

MAX_PAUSE = timedelta(days=30)
MAX_BODY = 1 << 16


def sign(secret: bytes, ts: str, method: str, path: str, body: bytes) -> str:
    m = hmac.new(secret, f"{ts}\n{method}\n{path}\n".encode(), hashlib.sha256)
    m.update(body)
    return m.hexdigest()


def signed_request(secret: bytes, method: str, url: str, path: str, body: bytes) -> urllib.request.Request:
    """A request another agent (or the CLI) will accept."""
    ts = str(int(time.time()))
    req = urllib.request.Request(url + path, data=body, method=method)
    req.add_header("X-Labkeeper-Time", ts)
    req.add_header("X-Labkeeper-Sig", sign(secret, ts, method, path, body))
    req.add_header("Content-Type", "application/json")
    return req


def send_request(req: urllib.request.Request, timeout: float) -> int:
    """Send req and return the HTTP status code; raises OSError when nothing answered."""
    try:
        with http_open(req, timeout=timeout) as resp:
            resp.read()
            return int(resp.status)
    except urllib.error.HTTPError as e:
        e.close()
        return int(e.code)
    except http.client.HTTPException as e:
        raise OSError(str(e)) from e


@dataclass
class ClusterResponse:
    lab: str = ""
    self_name: str = field(default="", metadata=jf("self"))
    dry_run: bool = False
    now: datetime | None = None
    machines: list[PeerView] = field(default_factory=list, metadata=jf(nullempty=True))
    events: list[Event] = field(default_factory=list, metadata=jf(nullempty=True))
    version: str = ""
    features: Features = field(default_factory=Features)


@dataclass
class ActionRequest:
    machine: str = ""
    for_: str = field(default="", metadata=jf("for", omitempty=True))  # e.g. "8h"
    reason: str = field(default="", metadata=jf(omitempty=True))
    by: str = field(default="", metadata=jf(omitempty=True))
    # Set when another agent passes a pause along; it is not passed on again.
    gossip: Pause | None = field(default=None, metadata=jf(omitempty=True))


def encode_json(v: Any, indent: int | None = None) -> bytes:
    """JSON the way Go's encoder writes it (HTML characters escaped)."""
    s = json.dumps(to_json(v), ensure_ascii=False, indent=indent,
                   separators=(",", ": ") if indent is not None else (",", ":"))
    for a, b in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), (" ", "\\u2028"),
                 (" ", "\\u2029")):
        s = s.replace(a, b)
    return s.encode()


def json_error(e: Exception, body: bytes) -> str:
    if not body.strip():
        return "unexpected end of JSON input"
    if isinstance(e, json.JSONDecodeError):
        return f"invalid JSON: {e.msg} (byte {e.pos})"
    return "json: " + str(e)


def index_html() -> bytes:
    return resources.files("labkeeper").joinpath("web/index.html").read_bytes()


_INT = re.compile(r"[+-]?[0-9]+\Z")


class Server:
    def __init__(self, cfg: Config, mon: Monitor, store: Store, secret: bytes, password: bytes) -> None:
        self.cfg = cfg
        self.mon = mon
        self.store = store
        self.secret = secret
        self.password = password
        self.timeout = cfg.peer.probe_timeout.total_seconds()
        self.now: Callable[[], datetime] = utcnow
        # Sends one signed request to another agent; swappable in tests.
        self.send: Callable[[urllib.request.Request], int] = lambda r: send_request(r, self.timeout)

    # --- auth ---------------------------------------------------------------

    def authorized(self, headers: Any, method: str, path: str, body: bytes) -> tuple[bool, str]:
        """Whether a write carries a valid signature (agents and the CLI) or
        the lab password (the status page)."""
        sig = headers.get("X-Labkeeper-Sig") or ""
        if sig and self.secret:
            ts = headers.get("X-Labkeeper-Time") or ""
            if not _INT.match(ts) or not -(1 << 63) <= int(ts) < (1 << 63):
                return False, "bad time"
            d = self.now().timestamp() - int(ts)
            if d > 120 or d < -120:
                return False, "clock skew over 2 minutes; check NTP"
            want = sign(self.secret, ts, method, path, body)
            if hmac.compare_digest(want.encode(), sig.encode("latin-1", "replace")):
                return True, "agent"
            return False, "bad signature (are the secret files the same?)"
        pw = headers.get("X-Labkeeper-Password") or ""
        if pw and not self.cfg.features.buttons:
            return False, "buttons are turned off on this machine (features.buttons); use the labkeeper command"
        if pw and self.password:
            if hmac.compare_digest(pw.encode("latin-1", "replace"), self.password):
                return True, "page"
            return False, "wrong lab password"
        return False, "this needs the lab password"

    # --- handlers -----------------------------------------------------------

    def handle(self, method: str, path: str, headers: Any, read_body: Callable[[], bytes]) -> tuple[int, dict[str, str], bytes]:
        """Answer one request: returns status, headers and body."""
        if path == "/":
            if not self.cfg.features.status_page:
                return _text(404, "The status page is turned off on this machine (features.status_page).")
            return 200, {"Content-Type": "text/html; charset=utf-8"}, index_html()
        if path == "/api/self":
            return _json(200, self.mon.self_info())
        if path == "/api/cluster":
            ev = self.store.events()[-100:]
            ev.sort(key=lambda e: e.at, reverse=True)
            cr = ClusterResponse(lab=self.cfg.lab, self_name=self.mon.self_name, dry_run=self.cfg.dry_run,
                                 now=utcnow(), machines=self.mon.views(), events=ev, version=VERSION,
                                 features=self.cfg.features)
            return _json(200, cr)
        kind = {"/api/pause": "pause", "/api/resume": "resume", "/api/wake": "wake",
                "/api/powercycle": "powercycle"}.get(path)
        if kind is None:
            return _text(404, "404 page not found")
        if method != "POST":
            return _err(405, "POST only")
        try:
            body = read_body()
        except (OSError, ValueError) as e:
            return _err(400, str(e))
        return self.action(kind, method, path, headers, body)

    def action(self, kind: str, method: str, path: str, headers: Any, body: bytes) -> tuple[int, dict[str, str], bytes]:
        ok, who = self.authorized(headers, method, path, body)
        if not ok:
            return _err(403, who)
        try:
            req = from_json(ActionRequest, json.loads(body), "actionRequest")
        except (ValueError, TypeError, UnicodeDecodeError) as e:
            return _err(400, "bad JSON: " + json_error(e, body))
        if req.gossip is not None:
            if who != "agent":
                return _err(403, "only agents pass pauses along")
            if self.cfg.machine(req.gossip.machine) is None:
                return _err(400, "unknown machine")
            if self.store.merge_pause(req.gossip):
                self.store.add_event(req.gossip.machine, "pause", describe_pause(req.gossip, self.now()))
            return _json(200, {"ok": self.mon.self_name})
        if self.cfg.machine(req.machine) is None:
            return _err(400, f"no machine {quote(req.machine)}")
        by = trim_bytes(req.by.strip().encode(), 40) or "someone"
        reason = trim_bytes(req.reason.encode(), 200)
        now = self.now()
        if kind == "wake":
            try:
                self.mon.manual_wake(req.machine, by)
            except LabkeeperError as e:
                return _err(409, str(e))
            return _json(200, {"ok": "wake sent from " + self.mon.self_name})
        if kind == "powercycle":
            try:
                self.mon.manual_power_cycle(req.machine, by)
            except LabkeeperError as e:
                return _err(409, str(e))
            return _json(200, {"ok": f"power cycle started from {self.mon.self_name}: plug off for "
                                     f"{format_duration(self.cfg.power.off_for)}, then on"})
        p = Pause(machine=req.machine, reason=reason, by=by, set_at=now, until=now)
        if kind == "pause":
            try:
                d = parse_duration(req.for_)
            except ValueError:
                d = timedelta(0)
            if d <= timedelta(0):
                return _err(400, "pause needs a length, like 8h")
            if d > MAX_PAUSE:
                return _err(400, "pauses are at most 30 days (720h)")
            p.until = now + d
        self.store.merge_pause(p)
        self.store.add_event(p.machine, "pause", describe_pause(p, now))
        acks, misses = self.push_pause(p)
        return _json(200, {"pause": p, "told": acks or None, "not_reached": misses or None})

    def push_pause(self, p: Pause) -> tuple[list[str], list[str]]:
        """Tell every other agent about a pause straight away, so a machine
        paused just before it is shut down is not woken again."""
        body = encode_json(ActionRequest(gossip=p))
        others = [m for m in self.cfg.machines if m.name != self.mon.self_name]
        if not others:
            return [], []

        def one(m: Any) -> bool:
            try:
                req = signed_request(self.secret, "POST", self.cfg.agent_url(m), "/api/pause", body)
                return self.send(req) == 200
            except (OSError, ValueError):
                return False

        with ThreadPoolExecutor(max_workers=len(others)) as ex:
            results = list(ex.map(one, others))
        acks = sorted(m.name for m, ok in zip(others, results, strict=True) if ok)
        misses = sorted(m.name for m, ok in zip(others, results, strict=True) if not ok)
        return acks, misses

    # --- serving ------------------------------------------------------------

    def listen(self, address: str) -> ThreadingHTTPServer:
        return make_http_server(address, self)


def _json(code: int, v: Any) -> tuple[int, dict[str, str], bytes]:
    return code, {"Content-Type": "application/json", "Cache-Control": "no-store"}, encode_json(v) + b"\n"


def _err(code: int, msg: str) -> tuple[int, dict[str, str], bytes]:
    return _json(code, {"error": msg})


def _text(code: int, msg: str) -> tuple[int, dict[str, str], bytes]:
    return code, {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"}, \
        (msg + "\n").encode()


def clean_path(p: str) -> str:
    """Go's path cleaning for request paths, keeping a trailing slash."""
    if p == "":
        return "/"
    if not p.startswith("/"):
        p = "/" + p
    np = posixpath.normpath(p)
    if np.startswith("//"):
        np = "/" + np.lstrip("/")
    if p.endswith("/") and np != "/":
        np += "/"
    return np


class _Handler(BaseHTTPRequestHandler):
    server_version = "labkeeper"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 60
    api: Server  # set on the subclass made for each server

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def send_response(self, code: int, message: str | None = None) -> None:
        # Like the base class, but without a Server header (Go sends none).
        self.log_request(code)
        self.send_response_only(code, message)
        self.send_header("Date", self.date_time_string())

    def _read_body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = bytearray()
            while True:
                line = self.rfile.readline(1024)
                size = int(line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                        pass
                    break
                chunk = self.rfile.read(size)
                self.rfile.readline(1024)
                out += chunk
                if len(out) > MAX_BODY:
                    self.close_connection = True
                    break
            return bytes(out[:MAX_BODY])
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0:
            raise ValueError("bad Content-Length")
        if n > MAX_BODY:
            self.close_connection = True
        return self.rfile.read(min(n, MAX_BODY))

    def _serve(self) -> None:
        u = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(u.path)
        cp = clean_path(path)
        if cp != path and self.command != "CONNECT":
            loc = urllib.parse.quote(cp) + ("?" + u.query if u.query else "")
            body = f'<a href="{loc}">Moved Permanently</a>.\n\n'.encode() if self.command in ("GET", "HEAD") else b""
            self._write(301, {"Location": loc, "Content-Type": "text/html; charset=utf-8"}, body)
            return
        read = False

        def read_body() -> bytes:
            nonlocal read
            read = True
            return self._read_body()

        try:
            code, hdrs, body = self.api.handle(self.command, path, self.headers, read_body)
        except Exception:  # an internal error must not kill the server
            log.exception("handling %s %s", self.command, path)
            code, hdrs, body = _text(500, "Internal Server Error")
        if not read and (self.headers.get("Content-Length") not in (None, "0")
                         or self.headers.get("Transfer-Encoding")):
            self.close_connection = True
        self._write(code, hdrs, body)

    def _write(self, code: int, hdrs: dict[str, str], body: bytes) -> None:
        self.send_response(code)
        for k, v in hdrs.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _serve


class _DualStackServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


def make_http_server(address: str, api: Server) -> ThreadingHTTPServer:
    """Listen on address like Go's net.Listen("tcp", address): an empty host
    means every address, IPv6 and IPv4."""
    try:
        host, port_s = split_host_port(address)
    except ValueError as e:
        raise LabkeeperError(f"listen tcp {address}: {e}") from None
    try:
        port = socket.getservbyname(port_s, "tcp") if port_s and not port_s.isdigit() else int(port_s or 0)
    except (OSError, ValueError):
        raise LabkeeperError(f"listen tcp {address}: unknown port") from None
    handler = type("Handler", (_Handler,), {"api": api})
    cls: type[ThreadingHTTPServer]
    if host == "" and socket.has_ipv6:
        class _V6(_DualStackServer):
            address_family = socket.AF_INET6

            def server_bind(self) -> None:
                try:
                    self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                except (OSError, AttributeError):
                    pass
                super().server_bind()
        cls, bind = _V6, ("::", port)
    else:
        cls = _DualStackServer
        if host and ":" in host:
            class _V6Only(_DualStackServer):
                address_family = socket.AF_INET6
            cls = _V6Only
        bind = (host or "0.0.0.0", port)
    try:
        return cls(bind, handler)
    except OSError as e:
        if host == "" and cls is not _DualStackServer and e.errno in (97, 47):  # no IPv6 here
            return _DualStackServer(("0.0.0.0", port), handler)
        raise LabkeeperError(f"listen tcp {address}: bind: {e.strerror or e}") from None


def server_address(s: ThreadingHTTPServer) -> str:
    host, port = s.server_address[:2]
    return f"[{host}]:{port}" if ":" in str(host) else f"{host}:{port}"


def serve(s: ThreadingHTTPServer, stop: threading.Event) -> None:
    """Serve until stop is set, then close."""
    t = threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True)
    t.start()
    stop.wait()
    s.shutdown()
    s.server_close()


def read_secret(path: str) -> bytes:
    """The trimmed contents of path; b"" when path is empty. Raises OSError."""
    if not path:
        return b""
    with open(path, "rb") as f:
        return f.read().strip()


def slack_alerter(path: str, lab: str) -> Callable[[str], None]:
    try:
        url = read_secret(path).decode()
    except (OSError, UnicodeDecodeError):
        url = ""
    if not url:
        return lambda msg: None

    def alert(msg: str) -> None:
        body = json.dumps({"text": f"[{lab} labkeeper] {msg}"}).encode()
        req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
        except (OSError, ValueError, http.client.HTTPException):
            pass
    return alert
