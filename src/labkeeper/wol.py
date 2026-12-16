"""Wake-on-LAN magic packets."""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING

from .util import errno_text, join_host_port, parse_mac, quote

if TYPE_CHECKING:
    from .config import Machine


def magic_packet(mac: str) -> bytes:
    """6 bytes of 0xFF followed by the MAC 16 times."""
    hw = parse_mac(mac)
    if hw is None or len(hw) != 6:
        raise ValueError(f"bad mac {quote(mac)}")
    return b"\xff" * 6 + hw * 16


def send_wake(m: Machine, port: int) -> None:
    """Broadcast a magic packet on the target's subnet. Sends three copies,
    since UDP can drop one. Raises OSError or ValueError on failure."""
    pkt = magic_packet(m.mac)
    dst = join_host_port(m.broadcast, str(port))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):
            try:
                s.sendto(pkt, (m.broadcast, port))
            except OSError as e:
                raise OSError(f"sending to {dst}: {errno_text(e)}") from None
