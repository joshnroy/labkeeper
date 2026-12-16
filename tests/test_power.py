import json
import threading
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

import pytest
from labtest import events_have, new_plug_monitor, new_test_monitor, view

from labkeeper.api import Server, signed_request
from labkeeper.config import ConfigError, Plug, decode_strict, default_config, load_config
from labkeeper.power import PlugError, power_cycle
from labkeeper.state import STATE_DOWN, STATE_NOT_RESPONDING, STATE_UNREACHABLE, Pause
from labkeeper.util import LabkeeperError, http_open

MIN = timedelta(minutes=1)
REPO = Path(__file__).resolve().parent.parent


def test_power_cycle_frozen_machine(tmp_path):
    mon, lab, fp = new_plug_monitor(tmp_path, "alpha")
    mon.tick()
    lab.state["node-1"] = STATE_NOT_RESPONDING
    for _ in range(19):
        mon.tick()
        lab.advance(MIN)
    assert len(fp.calls()) == 0, f"cycled before 20 minutes: {fp.calls()}"
    lab.advance(MIN)
    mon.tick()
    assert fp.calls() == ["10.0.1.3=false", "10.0.1.3=true"], \
        f"want off then on for node-1's plug, got {fp.calls()}"
    # Not again within the hour.
    lab.advance(30 * MIN)
    mon.tick()
    assert len(fp.calls()) == 2, f"cycled again within min_gap: {fp.calls()}"


def test_power_cycle_only_the_chosen_machine_acts(tmp_path):
    mon, lab, fp = new_plug_monitor(tmp_path, "node-2")  # alpha sorts first and is up, so alpha cycles
    mon.tick()
    lab.state["node-1"] = STATE_NOT_RESPONDING
    for _ in range(25):
        mon.tick()
        lab.advance(MIN)
    assert len(fp.calls()) == 0, f"node-2 cycled though alpha should: {fp.calls()}"


def test_power_cycle_respects_pause_dry_run_and_plug_off(tmp_path):
    # Paused: nothing.
    mon, lab, fp = new_plug_monitor(tmp_path / "1", "alpha")
    mon.tick()
    mon.store.merge_pause(Pause(machine="node-1", set_at=lab.t, until=lab.t + timedelta(hours=48)))
    lab.state["node-1"] = STATE_NOT_RESPONDING
    for _ in range(25):
        mon.tick()
        lab.advance(MIN)
    assert len(fp.calls()) == 0, f"cycled a paused machine: {fp.calls()}"

    # Dry run: logs only.
    mon, lab, fp = new_plug_monitor(tmp_path / "2", "alpha")
    mon.cfg.dry_run = True
    mon.tick()
    lab.state["node-1"] = STATE_NOT_RESPONDING
    for _ in range(25):
        mon.tick()
        lab.advance(MIN)
    assert len(fp.calls()) == 0 and events_have(mon, "would power-cycle"), f"dry run: calls {fp.calls()}"

    # Plug switched off by someone: left alone.
    mon, lab, fp = new_plug_monitor(tmp_path / "3", "alpha")
    fp.on["10.0.1.3"] = False
    mon.tick()
    lab.state["node-1"] = STATE_NOT_RESPONDING
    for _ in range(25):
        mon.tick()
        lab.advance(MIN)
    assert len(fp.calls()) == 0 and events_have(mon, "plug is switched off"), \
        f"turned on a plug someone switched off: {fp.calls()}"


def test_power_cycle_daily_limit(tmp_path):
    mon, lab, fp = new_plug_monitor(tmp_path, "alpha")
    mon.tick()
    lab.state["node-1"] = STATE_NOT_RESPONDING
    for _ in range(6 * 60):
        mon.tick()
        lab.advance(MIN)
    n = len(fp.calls()) // 2
    assert n == 3, f"want 3 cycles in 6 hours (max_per_day), got {n}"
    assert events_have(mon, "needs a person"), "no needs-a-person event after the limit"


def test_power_cycle_off_machine_after_wakes(tmp_path):
    mon, lab, fp = new_plug_monitor(tmp_path, "alpha")
    mon.tick()
    lab.state["node-1"] = STATE_UNREACHABLE
    for _ in range(60):
        mon.tick()
        lab.advance(MIN)
    assert len(lab.woke) >= 3, f"want 3 wakes first, got {lab.woke}"
    assert len(fp.calls()) == 2, f"want one cycle after 3 failed wakes, got {fp.calls()}"


def test_power_cycle_skipped_when_isolated(tmp_path):
    mon, lab, fp = new_plug_monitor(tmp_path, "alpha")
    mon.tick()
    for n in ("node-1", "node-2", "far"):
        lab.state[n] = STATE_UNREACHABLE
    for _ in range(120):
        mon.tick()
        lab.advance(MIN)
    assert len(fp.calls()) == 0 and events_have(mon, "reaches no other machine"), \
        f"cycled while reaching nobody: {fp.calls()}"


def test_manual_power_cycle(tmp_path):
    mon, _, fp = new_plug_monitor(tmp_path, "alpha")
    mon.cfg.dry_run = True  # a press by a person goes even in dry run
    with pytest.raises(LabkeeperError):
        mon.manual_power_cycle("alpha", "tester")  # a machine must not power-cycle itself
    mon.manual_power_cycle("node-1", "tester")
    assert len(fp.calls()) == 2, f"manual cycle calls: {fp.calls()}"
    mon.cfg.features.power_cycle = False
    with pytest.raises(LabkeeperError):
        mon.manual_power_cycle("node-1", "tester")  # cycled with features.power_cycle off


class FlakyPlug:
    def __init__(self, fail_ons_left: int) -> None:
        self.on = False
        self.fail_ons_left = fail_ons_left

    def state(self, p: Plug) -> bool:
        return self.on

    def set(self, p: Plug, on: bool) -> None:
        if on and self.fail_ons_left > 0:
            self.fail_ons_left -= 1
            raise PlugError("dropped")
        self.on = on


def test_power_cycle_retries_turning_back_on():
    power_cycle(FlakyPlug(2), Plug(address="x"), timedelta(seconds=1), lambda s: None)  # recovers after retries
    with pytest.raises(PlugError, match="LEFT OFF"):
        power_cycle(FlakyPlug(100), Plug(address="x"), timedelta(seconds=1), lambda s: None)


def test_feature_wake_off(tmp_path):
    mon, lab = new_test_monitor(tmp_path, "alpha")
    mon.cfg.features.wake = False
    mon.tick()
    lab.state["node-1"] = STATE_UNREACHABLE
    for _ in range(60):
        mon.tick()
        lab.advance(MIN)
    assert len(lab.woke) == 0, f"woke with features.wake off: {lab.woke}"
    v = view(mon, "node-1")
    assert v.state == STATE_DOWN, f"still shows the machine as down: {v.state}"
    with pytest.raises(LabkeeperError):
        mon.manual_wake("node-1", "tester")


def _status(req) -> int:
    try:
        with http_open(req, timeout=10) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_feature_status_page_and_buttons_off(tmp_path):
    mon, _ = new_test_monitor(tmp_path, "alpha")
    mon.cfg.features.status_page = False
    mon.cfg.features.buttons = False
    srv = Server(mon.cfg, mon, mon.store, mon.secret, b"pw")
    srv.send = lambda req: 200  # the other agents, without a network
    httpd = srv.listen("127.0.0.1:0")
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert _status(url + "/") == 404, "status page served while off"
        assert _status(url + "/api/self") == 200, "machines' API must stay on"
        body = json.dumps({"machine": "alpha", "for": "1h"}).encode()
        req = urllib.request.Request(url + "/api/pause", data=body, method="POST",
                                     headers={"X-Labkeeper-Password": "pw"})
        assert _status(req) == 403, "button worked while buttons off"
        # The command line (signed) still works.
        assert _status(signed_request(mon.secret, "POST", url, "/api/pause", body)) == 200, \
            "signed pause failed with buttons off"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_config_rejects_old_enabled_key():
    c = default_config()
    with pytest.raises(ConfigError, match="features:"):
        decode_strict(b"health:\n  enabled: false\n", c)
    c = default_config()
    decode_strict(b"features:\n  power_cycle: true\n  wake: false\n", c)
    assert c.features.power_cycle and not c.features.wake and c.features.watchdog, \
        f"features not merged with defaults: {c.features}"


def test_example_configs_load():
    for p in ("packaging/config.example.yaml", "packaging/config.alpha-nuc-pro6k.yaml"):
        try:
            load_config(str(REPO / p))
        except ConfigError as e:
            if "no such file" in str(e):
                continue  # the lab-specific file isn't in the public repo
            raise
