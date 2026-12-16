"""The labkeeper command."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import signal
import socket
import sys
import threading
import urllib.error
from datetime import timedelta
from typing import Any, Callable

from . import VERSION
from .api import ClusterResponse, Server, encode_json, read_secret, serve, server_address, signed_request, \
    slack_alerter
from .config import Config, feature_summary, load_config
from .flags import FlagSet
from .health import HealthWatcher
from .monitor import Monitor, describe_pause
from .network import NetWatcher
from .state import STATE_DOWN, Pause, open_store
from .util import (LabkeeperError, fmt_local_clock, format_duration, from_json, go_value, http_open, os_error,
                   quote, round_duration, spawn_thread, split_host_port, utcnow)
from .watchdog import Watchdog

log = logging.getLogger("labkeeper")

USAGE = """labkeeper keeps lab machines on: it wakes machines that are off or
asleep, and reboots its own machine when it hangs.

Usage:
  labkeeper run      [-config FILE]           run the agent (systemd does this)
  labkeeper status   [-config FILE]           show every machine as this one sees it
  labkeeper pause    MACHINE -for 8h [-reason TEXT]   stop wakes and reboots for a while
  labkeeper resume   MACHINE                  end a pause early
  labkeeper wake     MACHINE                  send a wake now
  labkeeper power-cycle MACHINE               turn its smart plug off and on again
  labkeeper check    [-config FILE]           check this machine's watchdog, Wake-on-LAN, sleep
  labkeeper setup    [-print] [-undo] [-nic NAME]   prepare this machine (needs sudo)
  labkeeper secret                            print a new random shared secret
  labkeeper version

Config defaults to /etc/labkeeper/config.yaml.
"""

DEFAULT_CONFIG = "/etc/labkeeper/config.yaml"


def _log_setup(with_time: bool) -> None:
    """Log lines to stderr, like Go's log package (with or without the date)."""
    root = logging.getLogger("labkeeper")
    for h in list(root.handlers):
        root.removeHandler(h)
    h = logging.StreamHandler(sys.stderr)
    if with_time:
        h.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y/%m/%d %H:%M:%S"))
    else:
        h.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(h)
    root.setLevel(logging.INFO)
    root.propagate = False


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    _log_setup(False)
    if not argv:
        sys.stdout.write(USAGE)
        return 2
    cmd, args = argv[0], argv[1:]
    try:
        if cmd == "run":
            cmd_run(args)
        elif cmd == "status":
            cmd_status(args)
        elif cmd in ("pause", "resume", "wake", "power-cycle"):
            cmd_action(cmd, args)
        elif cmd == "check":
            from .setup import cmd_check
            cmd_check(args)
        elif cmd == "setup":
            _need_linux("setup")
            from .setup import cmd_setup
            cmd_setup(args)
        elif cmd == "secret":
            print(secrets.token_hex(32))
        elif cmd in ("version", "-v", "--version"):
            print("labkeeper", VERSION)
        elif cmd in ("help", "-h", "--help"):
            sys.stdout.write(USAGE)
        else:
            sys.stderr.write(f"unknown command {quote(cmd)}\n\n{USAGE}")
            return 2
    except (LabkeeperError, OSError) as e:
        print("labkeeper:", e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


def _need_linux(what: str) -> None:
    if sys.platform != "linux":
        raise LabkeeperError(f"labkeeper {what} works on Linux only (this is {sys.platform}); "
                             "status, pause, resume, wake, check and version work here")


def _config_flag(fs: FlagSet) -> None:
    fs.string("config", DEFAULT_CONFIG, "config file")


def cmd_run(args: list[str]) -> None:
    fs = FlagSet("run")
    _config_flag(fs)
    fs.parse(args)
    _log_setup(True)
    cfg = load_config(fs.get_str("config"))
    _need_linux("run")
    self_name = cfg.detect_self()
    try:
        secret = read_secret(cfg.secret_file)
    except OSError as e:
        raise LabkeeperError(f"reading shared secret: {os_error('open', cfg.secret_file, e)} "
                             "(make one with: labkeeper secret)") from None
    if len(secret) < 16:
        raise LabkeeperError(f"shared secret in {cfg.secret_file} is too short")
    try:
        pw = read_secret(cfg.ui_password_file)
    except OSError as e:
        pw = b""
        log.info("no lab password file (%s): buttons on the status page are off",
                 os_error("open", cfg.ui_password_file, e))
    store = open_store(cfg.state_dir)
    h = HealthWatcher(cfg, self_name, store)
    mon = Monitor(cfg, self_name, store, h, secret)
    nw = NetWatcher(cfg, self_name, store, h, mon.reachable_peers)
    mon.net = nw
    wd = Watchdog(cfg.watchdog, cfg.features.watchdog)
    mon.wdog = wd
    if cfg.features.slack_alerts:
        mon.alert = slack_alerter(cfg.alerts.slack_webhook_file, cfg.lab)
    if cfg.features.power_cycle and cfg.plug_count() == 0:
        log.info("features.power_cycle is on, but no machine has a plug: in the config")
    srv = Server(cfg, mon, store, secret, pw)

    mode = "dry run (watching only)" if cfg.dry_run else "live"
    store.add_event(self_name, "start", f"labkeeper {VERSION} started, {mode}, {len(cfg.machines)} machines; "
                    f"{feature_summary(cfg.features)}")

    stop = threading.Event()

    def on_signal(signum: int, frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    wd_thread = threading.Thread(target=_or_exit(lambda: wd.run(stop, cfg.dry_run, store, self_name)), daemon=True)
    wd_thread.start()
    for target in (h.run, nw.run, mon.run):
        spawn_thread(_or_exit(lambda target=target: target(stop)))

    httpd = srv.listen(cfg.listen)
    log.info("status page on http://%s/", server_address(httpd))
    serve(httpd, stop)
    # Give the watchdog its chance to disarm cleanly (the magic close).
    wd_thread.join(timeout=5)


def _or_exit(f: Callable[[], None]) -> Callable[[], None]:
    """Run f; if it fails unexpectedly, log why and end the process, as a
    crash would in the Go version, so systemd starts labkeeper afresh rather
    than leaving it half running."""
    def run() -> None:
        try:
            f()
        except Exception:
            log.exception("labkeeper: unexpected error, exiting so systemd restarts it")
            logging.shutdown()
            os._exit(1)
    return run


def local_url(cfg: Config) -> str:
    try:
        port = split_host_port(cfg.listen)[1]
    except ValueError:
        port = ""
    return "http://127.0.0.1:" + (port or "7171")


def _not_running(e: Exception) -> LabkeeperError:
    reason = e.reason if isinstance(e, urllib.error.URLError) else e
    return LabkeeperError(f"agent not running here? {reason}")


def cmd_status(args: list[str]) -> None:
    fs = FlagSet("status")
    _config_flag(fs)
    fs.boolean("json", False, "print JSON")
    fs.parse(args)
    cfg = load_config(fs.get_str("config"))
    url = local_url(cfg) + "/api/cluster"
    try:
        with http_open(url, timeout=30) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        body = e.read()
    except (OSError, ValueError) as e:
        raise _not_running(e) from None
    try:
        cr = from_json(ClusterResponse, json.loads(body))
    except (ValueError, TypeError) as e:
        raise LabkeeperError(str(e)) from None
    if fs.get_bool("json"):
        print(encode_json(cr, indent=2).decode())
        return
    if cr.dry_run:
        print("Dry run: watching only, no automatic wakes or reboots.")
    rows = [["MACHINE", "STATE", "SSH", "UPTIME", "WAKE-ON-LAN", "WATCHDOG", "NOTE"]]
    now = utcnow()
    for m in cr.machines:
        up, wol, wd = "-", "-", "-"
        if m.info is not None:
            up = format_duration(round_duration(timedelta(seconds=int(m.info.uptime_sec)), timedelta(minutes=1)))
            wol = {"g": "on", "d": "OFF", "": "?"}.get(m.info.wake_on_lan, "") or m.info.wake_on_lan
            wd = m.info.watchdog
        note = m.detail
        if m.paused is not None:
            note = describe_pause(m.paused, now)
        if m.state == STATE_DOWN and m.next_wake is not None:
            note = f"{m.wakes} wakes sent; next {fmt_local_clock(m.next_wake)} by {m.sender}"
        ssh = m.ssh
        if ssh == "":
            ssh = "-"
        elif ssh != "ok":
            ssh = "FAIL"
            if note == "":
                note = m.ssh
        rows.append([m.name, m.state, ssh, up, wol, wd, note])
    sys.stdout.write(tabulate(rows))


def tabulate(rows: list[list[str]], padding: int = 2) -> str:
    """Line up columns like Go's tabwriter (the last cell is not padded)."""
    n = max(len(r) for r in rows)
    widths = [max((len(r[i]) for r in rows if i < len(r) - 1), default=0) for i in range(n)]
    out = []
    for r in rows:
        cells = [c + " " * (widths[i] + padding - len(c)) for i, c in enumerate(r[:-1])]
        out.append("".join(cells) + r[-1] + "\n")
    return "".join(out)


_DAYS = re.compile(r"\s*([+-]?[0-9]+)d")


def cmd_action(kind: str, args: list[str]) -> None:
    if not args or args[0].startswith("-"):
        raise LabkeeperError(f"usage: labkeeper {kind} MACHINE")
    machine = args[0]
    fs = FlagSet(kind)
    _config_flag(fs)
    fs.string("for", "", "how long, like 8h or 3d")
    fs.string("reason", "", "why (shown on the status page)")
    fs.parse(args[1:])
    cfg = load_config(fs.get_str("config"))
    try:
        secret = read_secret(cfg.secret_file)
    except OSError as e:
        raise LabkeeperError(f"reading {cfg.secret_file} (run with sudo): "
                             f"{os_error('open', cfg.secret_file, e)}") from None
    d = fs.get_str("for")
    if d.endswith("d") and (mt := _DAYS.match(d)) and abs(int(mt.group(1))) < 1 << 62:
        d = f"{24 * int(mt.group(1))}h"
    if kind == "pause" and d == "":
        raise LabkeeperError("a pause needs an end: add -for 8h (or 3d)")
    by = os.environ.get("SUDO_USER") or os.environ.get("USER", "")
    body = json.dumps({"machine": machine, **({"for": d} if d else {}),
                       **({"reason": fs.get_str("reason")} if fs.get_str("reason") else {}),
                       "by": f"{by}@{socket.gethostname()}"}, ensure_ascii=False).encode()
    req = signed_request(secret, "POST", local_url(cfg), "/api/" + kind.replace("-", ""), body)
    try:
        with http_open(req, timeout=60) as resp:
            code, out = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        code, out = e.code, e.read()
    except (OSError, ValueError) as e:
        raise _not_running(e) from None
    try:
        res = json.loads(out)
    except ValueError:
        res = None
    if not isinstance(res, dict):
        res = {}
    if code != 200:
        raise LabkeeperError(go_value(res.get("error")))
    if kind in ("wake", "power-cycle"):
        print(go_value(res.get("ok")))
        return
    try:
        p = from_json(Pause, res.get("pause"))
    except (ValueError, TypeError):
        p = Pause()
    print(f"{machine}: {describe_pause(p, utcnow())}")
    print(f"told: {go_value(res.get('told'))}")
    miss = res.get("not_reached")
    if isinstance(miss, list) and miss:
        print(f"not reached now (they'll learn within a minute of coming back): {go_value(miss)}")


if __name__ == "__main__":
    sys.exit(main())
