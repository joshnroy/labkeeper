package main

import (
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func newTestNet(t *testing.T, dry bool) (*NetWatcher, *time.Time, *int32) {
	h, now, _ := newTestHealth(t, dry)
	n := newNetWatcher(h.cfg, "agni", h.store, h, func() int { return 0 })
	n.now = h.now
	var restarts int32
	n.restart = func() (string, error) { atomic.AddInt32(&restarts, 1); return "ok", nil }
	n.step(netProbe{OK: true, Detail: "gateway answers"})
	return n, now, &restarts
}

var netDown = netProbe{OK: false, Iface: "wlp3s0", Gateway: "192.168.0.1", WiFi: true, Detail: "gateway doesn't answer"}

func countEvents(st *Store, substr string) int {
	c := 0
	for _, e := range st.Events() {
		if strings.Contains(e.Text, substr) {
			c++
		}
	}
	return c
}

func TestNetworkRestartsThenReboots(t *testing.T) {
	n, now, restarts := newTestNet(t, false)
	n.step(netDown)
	*now = now.Add(5 * time.Minute)
	n.step(netDown)
	*now = now.Add(5 * time.Minute)
	n.step(netDown)
	time.Sleep(50 * time.Millisecond) // restarts run in a goroutine
	if atomic.LoadInt32(restarts) != 2 {
		t.Fatalf("want 2 network restarts by 10 minutes, got %d", atomic.LoadInt32(restarts))
	}
	*now = now.Add(9 * time.Minute)
	n.step(netDown)
	if len(n.store.HealthReboots()) != 0 {
		t.Fatal("rebooted before 20 minutes")
	}
	*now = now.Add(time.Minute)
	n.step(netDown)
	if len(n.store.HealthReboots()) != 1 {
		t.Fatal("did not reboot after 20 minutes without network")
	}
	time.Sleep(50 * time.Millisecond)
	if atomic.LoadInt32(restarts) != 2 {
		t.Fatalf("restarted networking more than twice: %d", atomic.LoadInt32(restarts))
	}
}

func TestNetworkRecoveryResets(t *testing.T) {
	n, now, restarts := newTestNet(t, false)
	n.step(netDown)
	*now = now.Add(4 * time.Minute)
	n.step(netProbe{OK: true})
	*now = now.Add(4 * time.Minute)
	n.step(netDown)
	time.Sleep(50 * time.Millisecond)
	if atomic.LoadInt32(restarts) != 0 {
		t.Fatal("a working check in between should reset the clock")
	}
	if countEvents(n.store, "network back") != 1 {
		t.Fatal("no 'network back' event")
	}
}

func TestNetworkDryRunOnlyLogs(t *testing.T) {
	n, now, restarts := newTestNet(t, true)
	n.step(netDown)
	for i := 0; i < 45; i++ { // 22.5 minutes in 30 s steps
		*now = now.Add(30 * time.Second)
		n.step(netDown)
	}
	time.Sleep(50 * time.Millisecond)
	if atomic.LoadInt32(restarts) != 0 || len(n.store.HealthReboots()) != 0 {
		t.Fatal("dry run changed something")
	}
	if c := countEvents(n.store, "would restart networking"); c != 2 {
		t.Fatalf("want 2 'would restart networking' events, got %d", c)
	}
	if c := countEvents(n.store, "would reboot: no network"); c != 1 {
		t.Fatalf("want 1 'would reboot' event, got %d", c)
	}
}

func TestNetworkPauseAndNeverWorked(t *testing.T) {
	n, now, restarts := newTestNet(t, false)
	n.store.MergePause(Pause{Machine: "agni", Until: now.Add(time.Hour), SetAt: *now})
	n.step(netDown)
	*now = now.Add(25 * time.Minute)
	n.step(netDown)
	time.Sleep(50 * time.Millisecond)
	if atomic.LoadInt32(restarts) != 0 || len(n.store.HealthReboots()) != 0 {
		t.Fatal("acted on a paused machine")
	}

	// A machine whose network never worked since start isn't touched.
	h, now2, _ := newTestHealth(t, false)
	m := newNetWatcher(h.cfg, "agni", h.store, h, func() int { return 0 })
	m.now = h.now
	var r2 int32
	m.restart = func() (string, error) { atomic.AddInt32(&r2, 1); return "", nil }
	m.step(netDown)
	*now2 = now2.Add(30 * time.Minute)
	m.step(netDown)
	time.Sleep(50 * time.Millisecond)
	if atomic.LoadInt32(&r2) != 0 || len(h.store.HealthReboots()) != 0 {
		t.Fatal("acted on a network that never worked")
	}
}

func TestNetworkProbeCountsPeersAndTargets(t *testing.T) {
	h, _, _ := newTestHealth(t, true)
	peers := 0
	n := newNetWatcher(h.cfg, "agni", h.store, h, func() int { return peers })
	n.routeFn = func() (string, string) { return "eno1", "192.168.0.1" }
	n.pingFn = func(string) bool { return false }
	dialOK := false
	n.dialFn = func(string) bool { return dialOK }
	if n.probe().OK {
		t.Fatal("nothing answers, but probe says ok")
	}
	peers = 1
	if !n.probe().OK {
		t.Fatal("a lab machine answers, so the network works")
	}
	peers, dialOK = 0, true
	if !n.probe().OK {
		t.Fatal("an outside target answers, so the network works")
	}
	n.routeFn = func() (string, string) { return "", "" }
	dialOK = false
	if p := n.probe(); p.OK || !strings.Contains(p.Detail, "no default route") {
		t.Fatalf("want no default route, got %+v", p)
	}
}
