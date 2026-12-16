"""The WiZ plug driver against a fake plug on the loopback address."""

import json
import socket
import threading
from datetime import timedelta

import pytest

from labkeeper.config import Plug
from labkeeper.power import PlugError, WizDriver


class FakeWiz:
    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(5)
        self.on = True
        self.seen: list[dict] = []
        threading.Thread(target=self.serve, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.sock.getsockname()[1]}"

    def serve(self) -> None:
        while True:
            try:
                data, peer = self.sock.recvfrom(2048)
            except OSError:
                return
            req = json.loads(data)
            self.seen.append(req)
            if req["method"] == "getPilot":
                out = {"method": "getPilot", "result": {"state": self.on}}
            else:
                self.on = req["params"]["state"]
                out = {"method": "setPilot", "result": {"success": True}}
            self.sock.sendto(json.dumps(out).encode(), peer)


def test_wiz_state_and_set():
    fake = FakeWiz()
    d, p = WizDriver(timedelta(seconds=2)), Plug(type="wiz", address=fake.address)
    assert d.state(p) is True
    d.set(p, False)
    assert d.state(p) is False and fake.on is False
    assert fake.seen[1] == {"method": "setPilot", "params": {"state": False}}
    fake.sock.close()


def test_wiz_no_answer():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    addr = f"127.0.0.1:{s.getsockname()[1]}"  # bound but never answers
    with pytest.raises(PlugError, match="no answer from plug at"):
        WizDriver(timedelta(milliseconds=200)).state(Plug(type="wiz", address=addr))
    s.close()
