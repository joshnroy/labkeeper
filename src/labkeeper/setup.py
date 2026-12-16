"""labkeeper setup and labkeeper check: prepare this machine, and report
whether it is ready, without changing anything."""

from __future__ import annotations

import glob
import ipaddress
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from . import netif
from .api import read_secret
from .config import default_config, feature_summary, load_config
from .flags import FlagSet
from .network import NetWatcher, default_route, is_wifi
from .power import PlugError, WizDriver
from .sysinfo import cpu_vendor, default_nic, output, read_trim, run_cmd, wake_on_lan_setting, watchdog_summary
from .util import LabkeeperError, format_mac, from_json, jf, os_error, to_json, utcnow
from .watchdog import watchdog_module

# setup changes only the files listed here, so `setup -undo` can put
# everything back.
SYSCTL_FILE = "/etc/sysctl.d/90-labkeeper.conf"
WOL_UNIT_FILE = "/etc/systemd/system/labkeeper-wol.service"
SETUP_RECORD = "/var/lib/labkeeper/setup.json"

SLEEP_TARGETS = ["sleep.target", "suspend.target", "hibernate.target", "hybrid-sleep.target",
                 "suspend-then-hibernate.target"]

SYSCTL_BODY = """# Written by labkeeper setup. Remove with: sudo labkeeper setup -undo
# Reboot 10 seconds after a kernel panic instead of sitting on the panic screen.
kernel.panic = 10
# Treat a hard CPU lockup as a panic, so the line above reboots it.
kernel.hardlockup_panic = 1
# Deliberately NOT set: vm.panic_on_oom. Running out of memory should kill
# the biggest job, not reboot the machine.
"""

WOL_UNIT = """# Written by labkeeper setup. Turns on Wake-on-LAN (magic packet) at every boot.
[Unit]
Description=Turn on Wake-on-LAN for {nic} (labkeeper)
After=network-pre.target
Wants=network-pre.target

[Service]
Type=oneshot
ExecStart={ethtool} -s {nic} wol g
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""


@dataclass
class SetupRecord:
    at: datetime | None = None
    nic: str = ""
    nm_connection: str = field(default="", metadata=jf(omitempty=True))
    nm_old_wol: str = field(default="", metadata=jf(omitempty=True))
    masked_sleep: list[str] = field(default_factory=list, metadata=jf(nullempty=True))


@dataclass
class Step:
    what: str
    do: Callable[[], None]


def _err_text(e: BaseException) -> str:
    if isinstance(e, OSError) and e.filename:
        return os_error("open", str(e.filename), e)
    return str(e)


def nm_connection(nic: str) -> str:
    """The NetworkManager connection on nic, if NetworkManager runs it."""
    if shutil.which("nmcli") is None:
        return ""
    for line in output("nmcli", "-t", "-f", "NAME,DEVICE", "connection", "show", "--active").split("\n"):
        i = line.rfind(":")
        if i > 0 and line[i + 1:] == nic:
            return line[:i].replace("\\:", ":")
    return ""


def _write(path: str, body: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    os.chmod(path, 0o644)


def cmd_setup(args: list[str]) -> None:
    fs = FlagSet("setup")
    fs.boolean("print", False, "only print what would change")
    fs.boolean("undo", False, "put back everything setup changed")
    fs.string("nic", "", "wired network card for Wake-on-LAN (default: the one with the default route)")
    fs.string("config", "/etc/labkeeper/config.yaml", "config file")
    fs.parse(args)
    print_only, path = fs.get_bool("print"), fs.get_str("config")
    if not print_only and os.geteuid() != 0:
        raise LabkeeperError("run with sudo (or add -print to preview)")
    if fs.get_bool("undo"):
        setup_undo(print_only)
        return
    feat = default_config().features
    try:
        feat = load_config(path).features
    except LabkeeperError as e:
        print(f"(no usable config at {path}, so setting up every part: {e})")
    nic = fs.get_str("nic") or default_nic()
    if not nic:
        raise LabkeeperError("no default network card found; pass -nic NAME")
    if nic.startswith("wl") and feat.wake:
        raise LabkeeperError(f"{nic} looks like Wi-Fi; Wake-on-LAN needs the wired card, pass -nic")
    ethtool = shutil.which("ethtool") or ""
    if not ethtool and not print_only:
        raise LabkeeperError("ethtool is not installed: sudo apt install ethtool")
    ethtool = ethtool or "/usr/sbin/ethtool"
    rec = SetupRecord(at=utcnow(), nic=nic)
    conn = nm_connection(nic)
    wol_unit = WOL_UNIT.format(nic=nic, ethtool=ethtool)

    steps: list[Step] = []
    if feat.panic_reboot:
        def sysctl() -> None:
            _write(SYSCTL_FILE, SYSCTL_BODY)
            run_cmd("sysctl", "-q", "-p", SYSCTL_FILE)
        steps.append(Step(f"write {SYSCTL_FILE} (reboot 10 s after a kernel panic or hard lockup)", sysctl))

    def wol_unit_step() -> None:
        _write(WOL_UNIT_FILE, wol_unit)
        run_cmd("systemctl", "daemon-reload")
        run_cmd("systemctl", "enable", "labkeeper-wol.service")

    if feat.wake:
        steps.append(Step(f"turn on Wake-on-LAN for {nic} now (ethtool -s {nic} wol g)",
                          lambda: run_cmd(ethtool, "-s", nic, "wol", "g")))
        steps.append(Step(f"write and enable {WOL_UNIT_FILE} (turns Wake-on-LAN on at every boot)", wol_unit_step))
    if conn and feat.wake:
        def nm() -> None:
            rec.nm_connection = conn
            rec.nm_old_wol = output("nmcli", "-g", "802-3-ethernet.wake-on-lan", "connection", "show", conn)
            run_cmd("nmcli", "connection", "modify", conn, "802-3-ethernet.wake-on-lan", "magic")
        steps.append(Step(f'set Wake-on-LAN to magic packet on NetworkManager connection "{conn}" '
                          "(so NetworkManager doesn't turn it off)", nm))
    to_mask = [t for t in SLEEP_TARGETS if output("systemctl", "is-enabled", t) != "masked"]
    if to_mask and feat.no_sleep:
        def mask() -> None:
            rec.masked_sleep = to_mask
            run_cmd("systemctl", "mask", *to_mask)
        steps.append(Step(f"stop the machine from ever sleeping (systemctl mask {' '.join(to_mask)})", mask))
    mod = watchdog_module("auto")
    if mod and feat.watchdog:
        steps.append(Step(f"check that the watchdog driver {mod} exists (labkeeper loads it when it starts)",
                          lambda: run_cmd("modinfo", "-n", mod)))

    if not steps:
        print("Nothing to set up: the parts that need it are off under features: in the config.")
        return
    if print_only:
        print("labkeeper setup would:")
        for i, s in enumerate(steps, 1):
            print(f"  {i}. {s.what}")
        print("Nothing changed. Undo later with: sudo labkeeper setup -undo")
        return
    failed = 0
    for i, s in enumerate(steps, 1):
        mark = "ok"
        try:
            s.do()
        except (OSError, RuntimeError) as e:
            mark = "FAILED: " + _err_text(e)
            failed += 1
        print(f"{i}. {s.what} ... {mark}")
    try:
        os.makedirs(os.path.dirname(SETUP_RECORD), mode=0o755, exist_ok=True)
        _write(SETUP_RECORD, json.dumps(to_json(rec), indent=2, ensure_ascii=False))
    except OSError:
        pass
    print("\nNext: set the BIOS (see the install guide), then run: labkeeper check")
    if failed:
        raise LabkeeperError(f"{failed} step(s) failed")


def setup_undo(print_only: bool) -> None:
    rec = SetupRecord()
    try:
        with open(SETUP_RECORD, "rb") as f:
            rec = from_json(SetupRecord, json.loads(f.read()))
    except (OSError, ValueError, TypeError):
        pass

    def rm_sysctl() -> None:
        try:
            os.remove(SYSCTL_FILE)
        except FileNotFoundError:
            pass

    def rm_unit() -> None:
        try:
            run_cmd("systemctl", "disable", "labkeeper-wol.service")
        except RuntimeError:
            pass
        try:
            os.remove(WOL_UNIT_FILE)
        except OSError:
            pass
        run_cmd("systemctl", "daemon-reload")

    steps = [Step(f"remove {SYSCTL_FILE} (takes full effect at next boot)", rm_sysctl),
             Step("disable and remove labkeeper-wol.service", rm_unit)]
    if rec.nm_connection:
        old = rec.nm_old_wol or "default"
        steps.append(Step(f'set NetworkManager connection "{rec.nm_connection}" Wake-on-LAN back to {old}',
                          lambda: run_cmd("nmcli", "connection", "modify", rec.nm_connection,
                                          "802-3-ethernet.wake-on-lan", old)))
    if rec.masked_sleep:
        steps.append(Step(f"allow sleep again (systemctl unmask {' '.join(rec.masked_sleep)})",
                          lambda: run_cmd("systemctl", "unmask", *rec.masked_sleep)))
    if print_only:
        print("labkeeper setup -undo would:")
        for i, s in enumerate(steps, 1):
            print(f"  {i}. {s.what}")
        return
    for i, s in enumerate(steps, 1):
        mark = "ok"
        try:
            s.do()
        except (OSError, RuntimeError) as e:
            mark = "FAILED: " + _err_text(e)
        print(f"{i}. {s.what} ... {mark}")
    try:
        os.remove(SETUP_RECORD)
    except OSError:
        pass
    print("Wake-on-LAN stays on until the next boot; the BIOS settings are yours to change back.")


def cmd_check(args: list[str]) -> None:
    """Report whether this machine is ready, without changing anything."""
    fs = FlagSet("check")
    fs.string("config", "/etc/labkeeper/config.yaml", "config file")
    fs.parse(args)
    path = fs.get_str("config")

    def ok(good: bool, label: str, detail: str) -> None:
        mark = "ok  " if good else "FIX "
        print(f"  {mark} {label:<22} {detail}")

    def info(label: str, detail: str) -> None:
        print(f"  --   {label:<22} {detail}")

    def off(label: str, key: str) -> None:
        print(f"  off  {label:<22} turned off (features.{key})")

    feat = default_config().features
    cfg_err: LabkeeperError | None = None
    try:
        cfg = load_config(path)
        feat = cfg.features
    except LabkeeperError as e:
        cfg, cfg_err = None, e
    if sys.platform != "linux":
        print(f"(this is {sys.platform}; labkeeper runs its machine checks on Linux only)")

    print("This machine:")
    info("board", (read_trim("/sys/class/dmi/id/board_vendor") + " " + read_trim("/sys/class/dmi/id/board_name")).strip())
    mod = watchdog_module("auto")
    info("cpu", f"{cpu_vendor()} (watchdog driver {mod})")
    devs = glob.glob("/dev/watchdog*")
    if not feat.watchdog:
        off("watchdog chip", "watchdog")
    elif not devs:
        ok(False, "watchdog chip", f"no /dev/watchdog yet. Test: sudo modprobe {mod} && ls /dev/watchdog*")
    else:
        ok(True, "watchdog chip", watchdog_summary())
    nic = default_nic()
    wol = wake_on_lan_setting(nic)
    if not feat.wake:
        off("wake-on-lan", "wake")
    elif not nic:
        ok(False, "wake-on-lan", "no default network card")
    elif not wol:
        ok(False, "wake-on-lan", f"{nic}: couldn't read (install ethtool, run with sudo)")
    elif "g" in wol:
        ok(True, "wake-on-lan", f"{nic}: on (magic packet)")
    else:
        ok(False, "wake-on-lan", f"{nic}: off ({wol}); run sudo labkeeper setup")
    ifc = netif.by_name(nic) if nic else None
    if ifc is not None:
        info("mac", format_mac(ifc.mac) + " (use this in the config)")
        for ip, mask in ifc.ipv4:
            bc = ipaddress.IPv4Address(int(ip) | (~int(mask) & 0xFFFFFFFF))
            info("address", f"{ip}/{netif.prefix_len(mask)}, broadcast {bc}")
    iface, gw = default_route()
    if not iface:
        ok(False, "network", "no default route: this machine has no network right now")
    else:
        kind = "Wi-Fi" if is_wifi(iface) else "wired"
        p = NetWatcher(default_config(), "", None, None, lambda: 0).probe()
        ok(p.ok, "network", f"{iface} ({kind}), default route via {gw}: {p.detail}")
        if kind == "Wi-Fi" and feat.wake:
            ok(False, "wired for wakes", f"{iface} is Wi-Fi. Wake-on-LAN almost never works over Wi-Fi; "
               "plug in a cable and use the wired card's mac in the config")
    unmasked = [t for t in SLEEP_TARGETS if output("systemctl", "is-enabled", t) not in ("masked", "")]
    if feat.no_sleep:
        ok(not unmasked, "sleep off", "sleep targets masked" if not unmasked else
           "can still sleep: " + ", ".join(unmasked))
    else:
        off("sleep off", "no_sleep")
    panic_sec = read_trim("/proc/sys/kernel/panic")
    if feat.panic_reboot:
        ok(panic_sec not in ("0", ""), "reboot on panic", "kernel.panic = " + panic_sec)
    else:
        off("reboot on panic", "panic_reboot")
    oomd = output("systemctl", "is-active", "systemd-oomd")
    ok(oomd == "active", "systemd-oomd", oomd + " (stops memory thrashing before it freezes the machine)")
    info("BIOS", "can't be checked from here: AC power recovery = Power On, Wake on LAN on, ErP/deep sleep off")

    if cfg is None:
        print("\nConfig:", cfg_err)
        return
    print(f"\nConfig {path}:")
    try:
        self_name = cfg.detect_self()
    except LabkeeperError as e:
        ok(False, "this machine", str(e))
        return
    ok(True, "this machine", self_name + (" (dry run: watching only)" if cfg.dry_run else " (live)"))
    me = cfg.machine(self_name)
    assert me is not None
    mates = [m.name for m in cfg.machines if m.name != self_name and m.broadcast == me.broadcast]
    print("  --   features               " + feature_summary(cfg.features))
    if not cfg.features.wake:
        off("who can wake it", "wake")
    else:
        ok(bool(mates), "who can wake it", ", ".join(mates) if mates else
           "nobody: no other machine shares broadcast " + me.broadcast)
    if cfg.features.power_cycle:
        if cfg.plug_count() == 0:
            ok(False, "smart plugs", "power_cycle is on but no machine has a plug: in the config")
        d = WizDriver(cfg.power.timeout)
        for m in cfg.machines:
            if m.plug is None:
                continue
            try:
                on = d.state(m.plug)
            except PlugError as e:
                ok(False, "plug " + m.name, str(e))
            else:
                ok(on, "plug " + m.name, ("on at " if on else "reads OFF at ") + m.plug.address)
        info("BIOS for plugs", "each plugged machine needs Restore on AC Power Loss = Power On")
    try:
        read_secret(cfg.secret_file)
    except OSError as e:
        ok(False, "shared secret", _err_text(e))
    else:
        ok(True, "shared secret", cfg.secret_file)
