package main

import (
	"testing"
	"time"
)

func newTestHealth(t *testing.T, dry bool) (*HealthWatcher, *time.Time, *int) {
	cfg := testConfig(t)
	cfg.DryRun = dry
	st, _ := openStore(cfg.StateDir)
	h := newHealthWatcher(cfg, "agni", st)
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	reboots := 0
	h.now = func() time.Time { return now }
	h.uptime = func() float64 { return 86400 }
	h.reboot = func() error { reboots++; return nil }
	h.step(map[string]string{"sshd": "ok", "fork": "ok", "disk": "ok"})
	return h, &now, &reboots
}

var bad = map[string]string{"sshd": "connection refused", "fork": "ok", "disk": "ok"}
var good = map[string]string{"sshd": "ok", "fork": "ok", "disk": "ok"}

func TestHealthRebootsAfterTenMinutes(t *testing.T) {
	h, now, _ := newTestHealth(t, false)
	h.step(bad)
	*now = now.Add(9 * time.Minute)
	h.step(bad)
	if len(h.store.HealthReboots()) != 0 {
		t.Fatal("rebooted before 10 minutes")
	}
	*now = now.Add(time.Minute)
	h.step(bad)
	if len(h.store.HealthReboots()) != 1 {
		t.Fatal("did not reboot at 10 minutes")
	}
}

func TestHealthRecoveryResets(t *testing.T) {
	h, now, _ := newTestHealth(t, false)
	h.step(bad)
	*now = now.Add(8 * time.Minute)
	h.step(good)
	*now = now.Add(8 * time.Minute)
	h.step(bad)
	if len(h.store.HealthReboots()) != 0 {
		t.Fatal("a healthy check in between should reset the clock")
	}
}

func TestHealthRespectsPauseBootGraceAndLimits(t *testing.T) {
	h, now, _ := newTestHealth(t, false)
	h.store.MergePause(Pause{Machine: "agni", Until: now.Add(time.Hour), SetAt: *now})
	h.step(bad)
	*now = now.Add(11 * time.Minute)
	h.step(bad)
	if len(h.store.HealthReboots()) != 0 {
		t.Fatal("rebooted a paused machine")
	}

	h2, now2, _ := newTestHealth(t, false)
	h2.uptime = func() float64 { return 300 }
	h2.step(bad)
	*now2 = now2.Add(11 * time.Minute)
	h2.step(bad)
	if len(h2.store.HealthReboots()) != 0 {
		t.Fatal("rebooted inside boot grace")
	}

	h3, now3, _ := newTestHealth(t, false)
	for i := 0; i < 3; i++ {
		h3.store.RecordHealthReboot(now3.Add(-time.Duration(5-i) * time.Hour))
	}
	h3.step(bad)
	*now3 = now3.Add(11 * time.Minute)
	h3.step(bad)
	if len(h3.store.HealthReboots()) != 3 {
		t.Fatal("rebooted a 4th time in a day")
	}
}

func TestHealthDryRunNeverReboots(t *testing.T) {
	h, now, reboots := newTestHealth(t, true)
	h.step(bad)
	*now = now.Add(30 * time.Minute)
	h.step(bad)
	time.Sleep(10 * time.Millisecond)
	if *reboots != 0 || len(h.store.HealthReboots()) != 0 {
		t.Fatal("dry run rebooted")
	}
}

func TestHealthIgnoresChecksThatNeverPassed(t *testing.T) {
	h, now, _ := newTestHealth(t, false)
	h.passed = map[string]bool{"fork": true, "disk": true}
	for i := 0; i < 5; i++ {
		h.step(map[string]string{"sshd": "connection refused", "fork": "ok", "disk": "ok"})
		*now = now.Add(5 * time.Minute)
	}
	if len(h.store.HealthReboots()) != 0 || !h.Status().OK {
		t.Fatal("rebooted for a check that never passed (no SSH server)")
	}
}
