from datetime import timedelta

from labtest import BAD, GOOD, new_test_health

from labkeeper.state import Pause

MIN = timedelta(minutes=1)


def test_health_reboots_after_ten_minutes(tmp_path):
    h, now, _ = new_test_health(tmp_path, False)
    h.step(BAD)
    now.advance(9 * MIN)
    h.step(BAD)
    assert len(h.store.health_reboots()) == 0, "rebooted before 10 minutes"
    now.advance(MIN)
    h.step(BAD)
    assert len(h.store.health_reboots()) == 1, "did not reboot at 10 minutes"


def test_health_recovery_resets(tmp_path):
    h, now, _ = new_test_health(tmp_path, False)
    h.step(BAD)
    now.advance(8 * MIN)
    h.step(GOOD)
    now.advance(8 * MIN)
    h.step(BAD)
    assert len(h.store.health_reboots()) == 0, "a healthy check in between should reset the clock"


def test_health_respects_pause_boot_grace_and_limits(tmp_path):
    h, now, _ = new_test_health(tmp_path / "1", False)
    h.store.merge_pause(Pause(machine="alpha", until=now.t + timedelta(hours=1), set_at=now.t))
    h.step(BAD)
    now.advance(11 * MIN)
    h.step(BAD)
    assert len(h.store.health_reboots()) == 0, "rebooted a paused machine"

    h2, now2, _ = new_test_health(tmp_path / "2", False)
    h2.uptime = lambda: 300.0
    h2.step(BAD)
    now2.advance(11 * MIN)
    h2.step(BAD)
    assert len(h2.store.health_reboots()) == 0, "rebooted inside boot grace"

    h3, now3, _ = new_test_health(tmp_path / "3", False)
    for i in range(3):
        h3.store.record_health_reboot(now3.t - timedelta(hours=5 - i))
    h3.step(BAD)
    now3.advance(11 * MIN)
    h3.step(BAD)
    assert len(h3.store.health_reboots()) == 3, "rebooted a 4th time in a day"


def test_health_dry_run_never_reboots(tmp_path):
    h, now, reboots = new_test_health(tmp_path, True)
    h.step(BAD)
    now.advance(30 * MIN)
    h.step(BAD)
    assert reboots.n == 0 and len(h.store.health_reboots()) == 0, "dry run rebooted"


def test_health_ignores_checks_that_never_passed(tmp_path):
    h, now, _ = new_test_health(tmp_path, False)
    h.passed = {"fork": True, "disk": True}
    for _ in range(5):
        h.step({"sshd": "connection refused", "fork": "ok", "disk": "ok"})
        now.advance(5 * MIN)
    assert len(h.store.health_reboots()) == 0 and h.status().ok, \
        "rebooted for a check that never passed (no SSH server)"
