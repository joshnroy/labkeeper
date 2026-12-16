"""Details that keep the Python version reading and writing what the Go version did."""

from datetime import timedelta

import pytest

from labkeeper.config import ConfigError, decode_strict, default_config
from labkeeper.util import format_duration, parse_duration


@pytest.mark.parametrize("text,want", [("1h", "1h0m0s"), ("90m", "1h30m0s"), ("1.5h", "1h30m0s"),
                                       ("300ms", "300ms"), ("-5m", "-5m0s"), ("0", "0s"), ("1h2m3.5s", "1h2m3.5s")])
def test_durations(text, want):
    assert format_duration(parse_duration(text)) == want


@pytest.mark.parametrize("text", ["", "5", "1d", "5 minutes", "1h-2m"])
def test_bad_durations(text):
    with pytest.raises(ValueError):
        parse_duration(text)


MACHINES = ("machines:\n  - {name: a, mac: 10:22:33:44:55:66, address: 10.0.0.1, broadcast: 10.0.0.255}\n")


def test_yaml_reads_like_go():
    c = default_config()
    decode_strict("dry_run: no\nlab:\tx\npeer:\n  wol_port: 0x10\n  check_every: 30s\n" + MACHINES, c)
    assert c.dry_run is False and c.lab == "x" and c.peer.wol_port == 16
    assert c.peer.check_every == timedelta(seconds=30)
    assert c.machines[0].mac == "10:22:33:44:55:66", "a MAC is not a YAML 1.1 base-60 number"


@pytest.mark.parametrize("doc,msg", [
    ("lab: x\nlab: y\n", 'line 2: mapping key "lab" already defined at line 1'),
    ("foo: 1\n", "line 1: field foo not found in type main.Config"),
    ("dry_run: 'true'\n", "cannot unmarshal !!str `true` into bool"),
    ("peer:\n  check_every: 60\n", 'bad duration "60": time: missing unit in duration "60"'),
    ("machines: 5\n", "cannot unmarshal !!int `5` into []main.Machine"),
])
def test_yaml_errors_like_go(doc, msg):
    with pytest.raises(ConfigError) as e:
        decode_strict(doc, default_config())
    assert msg in str(e.value)
