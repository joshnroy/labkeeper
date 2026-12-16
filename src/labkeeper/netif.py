"""This machine's network cards: names, MACs and IPv4 addresses.

Uses the C library's getifaddrs through ctypes, so it needs nothing outside the
standard library and works on Linux and macOS. Any failure gives an empty list.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import ipaddress
import socket
import sys
from dataclasses import dataclass, field

IFF_UP = 0x1
IFF_LOOPBACK = 0x8

_AF_PACKET = 17  # Linux
_AF_LINK = 18  # BSD and macOS


@dataclass
class Interface:
    name: str
    flags: int = 0
    mac: bytes = b""
    # IPv4 addresses with their netmasks.
    ipv4: list[tuple[ipaddress.IPv4Address, ipaddress.IPv4Address]] = field(default_factory=list)

    @property
    def up(self) -> bool:
        return bool(self.flags & IFF_UP)

    @property
    def loopback(self) -> bool:
        return bool(self.flags & IFF_LOOPBACK)


class _IfAddrs(ctypes.Structure):
    pass


_IfAddrs._fields_ = [
    ("ifa_next", ctypes.POINTER(_IfAddrs)),
    ("ifa_name", ctypes.c_char_p),
    ("ifa_flags", ctypes.c_uint),
    ("ifa_addr", ctypes.c_void_p),
    ("ifa_netmask", ctypes.c_void_p),
    ("ifa_dstaddr", ctypes.c_void_p),
    ("ifa_data", ctypes.c_void_p),
]

_BSD = sys.platform == "darwin" or "bsd" in sys.platform


def _family(p: int) -> int:
    raw = ctypes.string_at(p, 2)
    if _BSD:  # sa_len, sa_family
        return raw[1]
    return int.from_bytes(raw, sys.byteorder)


def _ipv4(p: int) -> ipaddress.IPv4Address:
    return ipaddress.IPv4Address(ctypes.string_at(p + 4, 4))


def _mac(p: int) -> bytes:
    if _BSD:  # struct sockaddr_dl
        hdr = ctypes.string_at(p, 8)
        nlen, alen = hdr[5], hdr[6]
        return ctypes.string_at(p + 8 + nlen, alen)
    # struct sockaddr_ll: halen at 11, addr at 12
    halen = ctypes.string_at(p + 11, 1)[0]
    return ctypes.string_at(p + 12, min(halen, 8))


def interfaces() -> list[Interface]:
    """Every network card, in the order the system lists them."""
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
        getifaddrs, freeifaddrs = libc.getifaddrs, libc.freeifaddrs
    except (OSError, AttributeError):
        return []
    getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(_IfAddrs))]
    freeifaddrs.argtypes = [ctypes.POINTER(_IfAddrs)]
    head = ctypes.POINTER(_IfAddrs)()
    if getifaddrs(ctypes.byref(head)) != 0:
        return []
    out: dict[str, Interface] = {}
    try:
        p = head
        while p:
            ifa = p.contents
            name = (ifa.ifa_name or b"").decode("utf-8", "replace")
            itf = out.setdefault(name, Interface(name))
            itf.flags = ifa.ifa_flags
            if ifa.ifa_addr:
                fam = _family(ifa.ifa_addr)
                if fam == socket.AF_INET:
                    mask = _ipv4(ifa.ifa_netmask) if ifa.ifa_netmask else ipaddress.IPv4Address("255.255.255.255")
                    itf.ipv4.append((_ipv4(ifa.ifa_addr), mask))
                elif fam == (_AF_LINK if _BSD else _AF_PACKET):
                    mac = _mac(ifa.ifa_addr)
                    if any(mac):
                        itf.mac = mac
            p = ifa.ifa_next
    finally:
        freeifaddrs(head)
    return list(out.values())


def by_name(name: str) -> Interface | None:
    for i in interfaces():
        if i.name == name:
            return i
    return None


def prefix_len(mask: ipaddress.IPv4Address) -> int:
    return bin(int(mask)).count("1")
