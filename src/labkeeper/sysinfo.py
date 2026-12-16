"""Facts about this machine, and helpers to run other programs.

Most of it reads Linux's /proc and /sys. On other systems those reads give
empty or zero values instead of failing, so the module imports anywhere.
"""

from __future__ import annotations

import glob
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass

from . import netif
from .util import errno_text


@dataclass
class GPU:
    name: str = ""
    util_pct: float = 0.0
    mem_used_mb: float = 0.0
    mem_total_mb: float = 0.0
    temp_c: float = 0.0


# --- running programs --------------------------------------------------------

def exec_error(name: str, e: BaseException) -> str:
    """Why a program failed, in Go's words ("exit status 1")."""
    if isinstance(e, subprocess.TimeoutExpired):
        return "signal: killed"
    if isinstance(e, subprocess.CalledProcessError):
        if e.returncode < 0:
            return f"signal: {_signal_name(-e.returncode)}"
        return f"exit status {e.returncode}"
    if isinstance(e, FileNotFoundError) and os.sep not in name:
        return f'exec: "{name}": executable file not found in $PATH'
    if isinstance(e, OSError):
        return f"fork/exec {name}: {errno_text(e)}"
    return str(e)


def _signal_name(n: int) -> str:
    return {9: "killed", 15: "terminated", 2: "interrupt", 6: "aborted", 11: "segmentation fault"}.get(n, f"signal {n}")


def run_cmd(name: str, *args: str) -> None:
    """Run a program; raise RuntimeError with its output when it fails."""
    try:
        p = subprocess.run([name, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    except OSError as e:
        raise RuntimeError(f"{name} {' '.join(args)}: {exec_error(name, e)}: ") from None
    if p.returncode != 0:
        err = exec_error(name, subprocess.CalledProcessError(p.returncode, name))
        out = p.stdout.decode("utf-8", "replace").strip()
        raise RuntimeError(f"{name} {' '.join(args)}: {err}: {out}")


def output(name: str, *args: str) -> str:
    """A program's standard output, trimmed; "" if it can't run."""
    try:
        p = subprocess.run([name, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    except OSError:
        return ""
    return p.stdout.decode("utf-8", "replace").strip()


def run_quiet(timeout: float, name: str, *args: str) -> str | None:
    """A program's standard output, or None if it fails or takes too long."""
    try:
        p = subprocess.run([name, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None
    return p.stdout.decode("utf-8", "replace")


# --- /proc and /sys ----------------------------------------------------------

def read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def read_trim(path: str) -> str:
    return (read_text(path) or "").strip()


def read_float_fields(path: str) -> list[float]:
    out: list[float] = []
    for f in (read_text(path) or "").split():
        try:
            out.append(float(f))
        except ValueError:
            break
    return out


def uptime_sec() -> float:
    f = read_float_fields("/proc/uptime")
    return f[0] if f else 0.0


def meminfo() -> tuple[float, float]:
    """Total and available memory in MB."""
    total = avail = 0.0
    for line in (read_text("/proc/meminfo") or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            v = float(parts[1])
        except ValueError:
            v = 0.0
        if parts[0] == "MemTotal:":
            total = v / 1024
        elif parts[0] == "MemAvailable:":
            avail = v / 1024
    return total, avail


def disk_free(path: str) -> tuple[float, float]:
    """Free (for non-root users) and total space in GB."""
    try:
        st = os.statvfs(path)
    except (OSError, AttributeError):
        return 0.0, 0.0
    bs = float(st.f_frsize or st.f_bsize)
    return st.f_bavail * bs / 1e9, st.f_blocks * bs / 1e9


def default_nic() -> str:
    """The network card that carries the default route."""
    for line in (read_text("/proc/net/route") or "").splitlines():
        p = line.split()
        if len(p) > 2 and p[1] == "00000000" and p[0] != "Iface":
            return p[0]
    return ""


def wake_on_lan_setting(nic: str) -> str:
    if not nic:
        return ""
    out = run_quiet(3, "ethtool", nic)
    if out is None:
        return ""
    for line in out.split("\n"):
        line = line.strip()
        if line.startswith("Wake-on:"):
            return line[len("Wake-on:"):].strip()
    return ""


def watchdog_summary() -> str:
    if not glob.glob("/dev/watchdog*"):
        return "no watchdog device"
    s = read_trim("/sys/class/watchdog/watchdog0/identity") or "watchdog"
    if t := read_trim("/sys/class/watchdog/watchdog0/timeout"):
        s += ", timeout " + t + "s"
    if st := read_trim("/sys/class/watchdog/watchdog0/state"):
        s += ", " + st
    return s


def nvidia_gpus() -> list[GPU]:
    out = run_quiet(5, "nvidia-smi",
                    "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                    "--format=csv,noheader,nounits")
    if out is None:
        return []

    def num(s: str) -> float:
        try:
            return float(s.strip())
        except ValueError:
            return 0.0

    gpus = []
    for line in out.strip().split("\n"):
        p = line.split(",")
        if len(p) < 5:
            continue
        gpus.append(GPU(name=p[0].strip(), util_pct=num(p[1]), mem_used_mb=num(p[2]),
                        mem_total_mb=num(p[3]), temp_c=num(p[4])))
    return gpus


class SlowInfo:
    """Caches the parts that run other programs, for 30 seconds."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at: float | None = None
        self._gpus: list[GPU] = []
        self._wol = self._nic = self._wdog = ""

    def get(self) -> tuple[list[GPU], str, str, str]:
        with self._lock:
            if self._at is None or time.monotonic() - self._at > 30:
                self._nic = default_nic()
                self._gpus = nvidia_gpus()
                self._wol = wake_on_lan_setting(self._nic)
                self._wdog = watchdog_summary()
                self._at = time.monotonic()
            return list(self._gpus), self._wol, self._nic, self._wdog


def proc_count() -> int:
    b = read_text("/proc/cpuinfo")
    if b is None:
        return 0
    return b.count("\nprocessor") + (1 if b.startswith("processor") else 0)


def cpu_vendor() -> str:
    s = read_text("/proc/cpuinfo") or ""
    if "GenuineIntel" in s:
        return "intel"
    if "AuthenticAMD" in s:
        return "amd"
    return ""


def hostname() -> str:
    return socket.gethostname()


_SKIP_PREFIXES = ("docker", "br-", "veth", "virbr")


def lan_addresses() -> list[str]:
    """IPv4 addresses on real network cards (and Tailscale), skipping
    loopback and container bridges, like "eno1 192.168.0.21/24"."""
    out = []
    for i in netif.interfaces():
        if i.loopback or not i.up or i.name.startswith(_SKIP_PREFIXES):
            continue
        for ip, mask in i.ipv4:
            out.append(f"{i.name} {ip}/{netif.prefix_len(mask)}")
    return out


def interface_macs() -> list[str]:
    """MACs of this host's 6-byte network cards, like Go's net.Interfaces."""
    return [i.mac.hex(":") for i in netif.interfaces() if len(i.mac) == 6]
