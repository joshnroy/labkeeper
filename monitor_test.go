package main

import (
	"testing"
	"time"
)

func testConfig(t *testing.T) *Config {
	c := defaultConfig()
	c.DryRun = false
	c.StateDir = t.TempDir()
	c.Machines = []Machine{
		{Name: "pro6000-2", MAC: "aa:aa:aa:aa:aa:02", Address: "10.0.0.2", Broadcast: "10.0.0.255"},
		{Name: "agni", MAC: "aa:aa:aa:aa:aa:01", Address: "10.0.0.1", Broadcast: "10.0.0.255"},
		{Name: "pro6000-1", MAC: "aa:aa:aa:aa:aa:03", Address: "10.0.0.3", Broadcast: "10.0.0.255"},
		{Name: "far", MAC: "aa:aa:aa:aa:aa:04", Address: "10.9.0.4", Broadcast: "10.9.0.255"},
	}
	if err := c.validate(); err != nil {
		t.Fatal(err)
	}
	return &c
}

type fakeLab struct {
	t     time.Time
	state map[string]string
	woke  []string
}

func newTestMonitor(t *testing.T, self string) (*Monitor, *fakeLab) {
	cfg := testConfig(t)
	st, err := openStore(cfg.StateDir)
	if err != nil {
		t.Fatal(err)
	}
	h := newHealthWatcher(cfg, self, st)
	mon := newMonitor(cfg, self, st, h, []byte("0123456789abcdef0123"))
	lab := &fakeLab{t: time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC), state: map[string]string{}}
	for _, m := range cfg.Machines {
		lab.state[m.Name] = StateUp
	}
	mon.now = func() time.Time { return lab.t }
	mon.probeFn = func(m *Machine) (string, string, *SelfInfo) {
		s := lab.state[m.Name]
		if s == StateUp {
			return s, "", &SelfInfo{Name: m.Name}
		}
		return s, "", nil
	}
	mon.wakeFn = func(m *Machine) error { lab.woke = append(lab.woke, m.Name); return nil }
	return mon, lab
}

func (l *fakeLab) advance(d time.Duration) { l.t = l.t.Add(d) }

func view(mon *Monitor, name string) PeerView {
	mon.mu.Lock()
	defer mon.mu.Unlock()
	return mon.peers[name].view
}

func TestConfigSortsByName(t *testing.T) {
	c := testConfig(t)
	if c.Machines[0].Name != "agni" || c.Machines[3].Name != "pro6000-2" {
		t.Fatalf("not sorted: %v", c.Machines)
	}
}

func TestWakeScheduleAndBackoff(t *testing.T) {
	mon, lab := newTestMonitor(t, "agni")
	mon.Tick()
	lab.state["pro6000-1"] = StateUnreachable

	// Unreachable for less than 3 minutes: no wake yet.
	for i := 0; i < 3; i++ {
		mon.Tick()
		if len(lab.woke) != 0 {
			t.Fatalf("woke too early at tick %d", i)
		}
		lab.advance(time.Minute)
	}
	// 3 minutes quiet: down, first wake goes from agni (first by name).
	mon.Tick()
	if v := view(mon, "pro6000-1"); v.State != StateDown || v.Sender != "agni" {
		t.Fatalf("want down via agni, got %s via %q", v.State, v.Sender)
	}
	if len(lab.woke) != 1 {
		t.Fatalf("want 1 wake, got %v", lab.woke)
	}
	// Next wakes at +5, +10, +20, +40 min, then hourly.
	gaps := []time.Duration{5, 10, 20, 40, 60, 60}
	for n, g := range gaps {
		lab.advance((g - 1) * time.Minute)
		mon.Tick()
		if len(lab.woke) != n+1 {
			t.Fatalf("wake %d sent early (gap %v)", n+2, g)
		}
		lab.advance(time.Minute)
		mon.Tick()
		if len(lab.woke) != n+2 {
			t.Fatalf("wake %d not sent after %v; woke=%v", n+2, g, lab.woke)
		}
	}
	if !view(mon, "pro6000-1").NeedsAttention {
		t.Fatal("should need attention after several wakes")
	}
	// It comes back: counters reset.
	lab.state["pro6000-1"] = StateUp
	mon.Tick()
	if v := view(mon, "pro6000-1"); v.State != StateUp || v.Wakes != 0 || v.NeedsAttention {
		t.Fatalf("not reset: %+v", v)
	}
}

func TestOnlyFirstLiveMachineSends(t *testing.T) {
	// pro6000-2 sees pro6000-1 down. agni is up and sorts first, so agni sends.
	mon, lab := newTestMonitor(t, "pro6000-2")
	lab.state["pro6000-1"] = StateUnreachable
	mon.Tick()
	lab.advance(3 * time.Minute)
	mon.Tick()
	if len(lab.woke) != 0 {
		t.Fatalf("pro6000-2 should leave it to agni, but sent %v", lab.woke)
	}
	if v := view(mon, "pro6000-1"); v.Sender != "agni" || v.Wakes != 1 {
		t.Fatalf("want sender agni and schedule advanced, got %+v", v)
	}
	// agni goes off too: now pro6000-2 is the first live machine.
	lab.state["agni"] = StateUnreachable
	lab.advance(5 * time.Minute)
	mon.Tick()
	if len(lab.woke) != 1 || lab.woke[0] != "pro6000-1" {
		t.Fatalf("pro6000-2 should take over, woke=%v", lab.woke)
	}
}

func TestOtherSubnetNeverWokenFromHere(t *testing.T) {
	mon, lab := newTestMonitor(t, "agni")
	lab.state["far"] = StateUnreachable
	mon.Tick()
	lab.advance(4 * time.Minute)
	mon.Tick()
	if len(lab.woke) != 0 {
		t.Fatalf("sent a wake across subnets: %v", lab.woke)
	}
	if v := view(mon, "far"); v.Sender != "" {
		t.Fatalf("far has no subnet mate, sender should be empty, got %q", v.Sender)
	}
}

func TestPauseStopsWakes(t *testing.T) {
	mon, lab := newTestMonitor(t, "agni")
	mon.store.MergePause(Pause{Machine: "pro6000-1", Until: lab.t.Add(8 * time.Hour), SetAt: lab.t, By: "josh"})
	lab.state["pro6000-1"] = StateUnreachable
	mon.Tick()
	lab.advance(30 * time.Minute)
	mon.Tick()
	if len(lab.woke) != 0 {
		t.Fatalf("woke a paused machine: %v", lab.woke)
	}
	// Pause ends: wakes start.
	lab.advance(8 * time.Hour)
	mon.Tick()
	if len(lab.woke) != 1 {
		t.Fatalf("want a wake after the pause ended, got %v", lab.woke)
	}
}

func TestPauseMergeNewestWins(t *testing.T) {
	mon, lab := newTestMonitor(t, "agni")
	p1 := Pause{Machine: "pro6000-1", Until: lab.t.Add(8 * time.Hour), SetAt: lab.t}
	resume := Pause{Machine: "pro6000-1", Until: lab.t.Add(time.Minute), SetAt: lab.t.Add(time.Minute)}
	if !mon.store.MergePause(resume) || mon.store.MergePause(p1) {
		t.Fatal("older pause should not replace a newer resume")
	}
}

func TestDryRunSendsNothing(t *testing.T) {
	mon, lab := newTestMonitor(t, "agni")
	mon.cfg.DryRun = true
	lab.state["pro6000-1"] = StateUnreachable
	mon.Tick()
	lab.advance(4 * time.Minute)
	mon.Tick()
	if len(lab.woke) != 0 {
		t.Fatalf("dry run sent a wake: %v", lab.woke)
	}
	if v := view(mon, "pro6000-1"); v.Wakes != 1 {
		t.Fatalf("dry run should still track the schedule, got %+v", v)
	}
}

func TestAgentDownIsNotWoken(t *testing.T) {
	mon, lab := newTestMonitor(t, "agni")
	lab.state["pro6000-1"] = StateAgentDown
	for i := 0; i < 10; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if len(lab.woke) != 0 {
		t.Fatalf("woke a machine that is on: %v", lab.woke)
	}
}

func TestMagicPacket(t *testing.T) {
	p, err := magicPacket("01:02:03:04:05:06")
	if err != nil || len(p) != 102 {
		t.Fatalf("len %d err %v", len(p), err)
	}
	for i := 0; i < 6; i++ {
		if p[i] != 0xff {
			t.Fatal("header")
		}
	}
	if p[6] != 1 || p[101] != 6 {
		t.Fatal("body")
	}
}
