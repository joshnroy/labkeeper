from datetime import timedelta

from labtest import NET_DOWN, Counter, count_events, new_test_health, new_test_net

from labkeeper.network import NetProbe, NetWatcher
from labkeeper.state import Pause

MIN = timedelta(minutes=1)


def test_network_restarts_then_reboots(tmp_path):
    n, now, restarts = new_test_net(tmp_path, False)
    n.step(NET_DOWN)
    now.advance(5 * MIN)
    n.step(NET_DOWN)
    now.advance(5 * MIN)
    n.step(NET_DOWN)
    assert restarts.n == 2, f"want 2 network restarts by 10 minutes, got {restarts.n}"
    now.advance(9 * MIN)
    n.step(NET_DOWN)
    assert len(n.store.health_reboots()) == 0, "rebooted before 20 minutes"
    now.advance(MIN)
    n.step(NET_DOWN)
    assert len(n.store.health_reboots()) == 1, "did not reboot after 20 minutes without network"
    assert restarts.n == 2, f"restarted networking more than twice: {restarts.n}"


def test_network_recovery_resets(tmp_path):
    n, now, restarts = new_test_net(tmp_path, False)
    n.step(NET_DOWN)
    now.advance(4 * MIN)
    n.step(NetProbe(ok=True))
    now.advance(4 * MIN)
    n.step(NET_DOWN)
    assert restarts.n == 0, "a working check in between should reset the clock"
    assert count_events(n.store, "network back") == 1, "no 'network back' event"


def test_network_dry_run_only_logs(tmp_path):
    n, now, restarts = new_test_net(tmp_path, True)
    n.step(NET_DOWN)
    for _ in range(45):  # 22.5 minutes in 30 s steps
        now.advance(timedelta(seconds=30))
        n.step(NET_DOWN)
    assert restarts.n == 0 and len(n.store.health_reboots()) == 0, "dry run changed something"
    c = count_events(n.store, "would restart networking")
    assert c == 2, f"want 2 'would restart networking' events, got {c}"
    c = count_events(n.store, "would reboot: no network")
    assert c == 1, f"want 1 'would reboot' event, got {c}"


def test_network_pause_and_never_worked(tmp_path):
    n, now, restarts = new_test_net(tmp_path / "1", False)
    n.store.merge_pause(Pause(machine="alpha", until=now.t + timedelta(hours=1), set_at=now.t))
    n.step(NET_DOWN)
    now.advance(25 * MIN)
    n.step(NET_DOWN)
    assert restarts.n == 0 and len(n.store.health_reboots()) == 0, "acted on a paused machine"

    # A machine whose network never worked since start isn't touched.
    h, now2, _ = new_test_health(tmp_path / "2", False)
    m = NetWatcher(h.cfg, "alpha", h.store, h, lambda: 0)
    m.now = h.now
    r2 = Counter()

    def restart():
        r2.n += 1
        return "", None

    m.restart = restart
    m.spawn = lambda f: f()
    m.step(NET_DOWN)
    now2.advance(30 * MIN)
    m.step(NET_DOWN)
    assert r2.n == 0 and len(h.store.health_reboots()) == 0, "acted on a network that never worked"


def test_network_probe_counts_peers_and_targets(tmp_path):
    h, _, _ = new_test_health(tmp_path, True)
    peers = [0]
    n = NetWatcher(h.cfg, "alpha", h.store, h, lambda: peers[0])
    n.route_fn = lambda: ("eno1", "192.168.0.1")
    n.ping_fn = lambda ip: False
    dial_ok = [False]
    n.dial_fn = lambda addr: dial_ok[0]
    assert not n.probe().ok, "nothing answers, but probe says ok"
    peers[0] = 1
    assert n.probe().ok, "a lab machine answers, so the network works"
    peers[0], dial_ok[0] = 0, True
    assert n.probe().ok, "an outside target answers, so the network works"
    n.route_fn = lambda: ("", "")
    dial_ok[0] = False
    p = n.probe()
    assert not p.ok and "no default route" in p.detail, f"want no default route, got {p}"
