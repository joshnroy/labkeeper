from datetime import timedelta

from labtest import lab_config, new_test_monitor, view

from labkeeper.state import STATE_AGENT_DOWN, STATE_DOWN, STATE_UNREACHABLE, STATE_UP, Pause
from labkeeper.wol import magic_packet

MIN = timedelta(minutes=1)


def test_config_sorts_by_name(tmp_path):
    c = lab_config(tmp_path)
    assert c.machines[0].name == "alpha" and c.machines[3].name == "node-2", f"not sorted: {c.machines}"


def test_wake_schedule_and_backoff(tmp_path):
    mon, lab = new_test_monitor(tmp_path, "alpha")
    mon.tick()
    lab.state["node-1"] = STATE_UNREACHABLE

    # Unreachable for less than 3 minutes: no wake yet.
    for i in range(3):
        mon.tick()
        assert len(lab.woke) == 0, f"woke too early at tick {i}"
        lab.advance(MIN)
    # 3 minutes quiet: down, first wake goes from alpha (first by name).
    mon.tick()
    v = view(mon, "node-1")
    assert v.state == STATE_DOWN and v.sender == "alpha", f"want down via alpha, got {v.state} via {v.sender!r}"
    assert len(lab.woke) == 1, f"want 1 wake, got {lab.woke}"
    # Next wakes at +5, +10, +20, +40 min, then hourly.
    gaps = [5, 10, 20, 40, 60, 60]
    for n, g in enumerate(gaps):
        lab.advance((g - 1) * MIN)
        mon.tick()
        assert len(lab.woke) == n + 1, f"wake {n + 2} sent early (gap {g}m)"
        lab.advance(MIN)
        mon.tick()
        assert len(lab.woke) == n + 2, f"wake {n + 2} not sent after {g}m; woke={lab.woke}"
    assert view(mon, "node-1").needs_attention, "should need attention after several wakes"
    # It comes back: counters reset.
    lab.state["node-1"] = STATE_UP
    mon.tick()
    v = view(mon, "node-1")
    assert v.state == STATE_UP and v.wakes == 0 and not v.needs_attention, f"not reset: {v}"


def test_only_first_live_machine_sends(tmp_path):
    # node-2 sees node-1 down. alpha is up and sorts first, so alpha sends.
    mon, lab = new_test_monitor(tmp_path, "node-2")
    lab.state["node-1"] = STATE_UNREACHABLE
    mon.tick()
    lab.advance(3 * MIN)
    mon.tick()
    assert len(lab.woke) == 0, f"node-2 should leave it to alpha, but sent {lab.woke}"
    v = view(mon, "node-1")
    assert v.sender == "alpha" and v.wakes == 1, f"want sender alpha and schedule advanced, got {v}"
    # alpha goes off too: now node-2 is the first live machine.
    lab.state["alpha"] = STATE_UNREACHABLE
    lab.advance(5 * MIN)
    mon.tick()
    assert lab.woke == ["node-1"], f"node-2 should take over, woke={lab.woke}"


def test_other_subnet_never_woken_from_here(tmp_path):
    mon, lab = new_test_monitor(tmp_path, "alpha")
    lab.state["far"] = STATE_UNREACHABLE
    mon.tick()
    lab.advance(4 * MIN)
    mon.tick()
    assert len(lab.woke) == 0, f"sent a wake across subnets: {lab.woke}"
    v = view(mon, "far")
    assert v.sender == "", f"far has no subnet mate, sender should be empty, got {v.sender!r}"


def test_pause_stops_wakes(tmp_path):
    mon, lab = new_test_monitor(tmp_path, "alpha")
    mon.store.merge_pause(Pause(machine="node-1", until=lab.t + timedelta(hours=8), set_at=lab.t, by="tester"))
    lab.state["node-1"] = STATE_UNREACHABLE
    mon.tick()
    lab.advance(30 * MIN)
    mon.tick()
    assert len(lab.woke) == 0, f"woke a paused machine: {lab.woke}"
    # Pause ends: wakes start.
    lab.advance(timedelta(hours=8))
    mon.tick()
    assert len(lab.woke) == 1, f"want a wake after the pause ended, got {lab.woke}"


def test_pause_merge_newest_wins(tmp_path):
    mon, lab = new_test_monitor(tmp_path, "alpha")
    p1 = Pause(machine="node-1", until=lab.t + timedelta(hours=8), set_at=lab.t)
    resume = Pause(machine="node-1", until=lab.t + MIN, set_at=lab.t + MIN)
    assert mon.store.merge_pause(resume) and not mon.store.merge_pause(p1), \
        "older pause should not replace a newer resume"


def test_dry_run_sends_nothing(tmp_path):
    mon, lab = new_test_monitor(tmp_path, "alpha")
    mon.cfg.dry_run = True
    lab.state["node-1"] = STATE_UNREACHABLE
    mon.tick()
    lab.advance(4 * MIN)
    mon.tick()
    assert len(lab.woke) == 0, f"dry run sent a wake: {lab.woke}"
    v = view(mon, "node-1")
    assert v.wakes == 1, f"dry run should still track the schedule, got {v}"


def test_agent_down_is_not_woken(tmp_path):
    mon, lab = new_test_monitor(tmp_path, "alpha")
    lab.state["node-1"] = STATE_AGENT_DOWN
    for _ in range(10):
        mon.tick()
        lab.advance(MIN)
    assert len(lab.woke) == 0, f"woke a machine that is on: {lab.woke}"


def test_magic_packet():
    p = magic_packet("01:02:03:04:05:06")
    assert len(p) == 102
    assert p[:6] == b"\xff" * 6, "header"
    assert p[6] == 1 and p[101] == 6, "body"
