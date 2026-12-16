package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

type fakePlugs struct {
	mu    sync.Mutex
	on    map[string]bool
	calls []string
	fail  bool
}

func (f *fakePlugs) State(p *Plug) (bool, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.fail {
		return false, fmt.Errorf("no answer")
	}
	return f.on[p.Address], nil
}

func (f *fakePlugs) Set(p *Plug, on bool) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.fail {
		return fmt.Errorf("no answer")
	}
	f.on[p.Address] = on
	f.calls = append(f.calls, fmt.Sprintf("%s=%v", p.Address, on))
	return nil
}

func (f *fakePlugs) Calls() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.calls...)
}

// newPlugMonitor gives every machine a plug and turns power cycling on.
func newPlugMonitor(t *testing.T, self string) (*Monitor, *fakeLab, *fakePlugs) {
	mon, lab := newTestMonitor(t, self)
	mon.cfg.Features.PowerCycle = true
	fp := &fakePlugs{on: map[string]bool{}}
	for i := range mon.cfg.Machines {
		m := &mon.cfg.Machines[i]
		m.Plug = &Plug{Type: "wiz", Address: "10.0.1." + m.MAC[len(m.MAC)-1:]}
		fp.on[m.Plug.Address] = true
	}
	mon.plugs = fp
	mon.sleep = func(time.Duration) {}
	mon.spawn = func(f func()) { f() }
	return mon, lab, fp
}

func eventsHave(mon *Monitor, sub string) bool {
	for _, e := range mon.store.Events() {
		if strings.Contains(e.Text, sub) {
			return true
		}
	}
	return false
}

func TestPowerCycleFrozenMachine(t *testing.T) {
	mon, lab, fp := newPlugMonitor(t, "agni")
	mon.Tick()
	lab.state["pro6000-1"] = StateNotResponding
	for i := 0; i < 19; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if len(fp.Calls()) != 0 {
		t.Fatalf("cycled before 20 minutes: %v", fp.Calls())
	}
	lab.advance(time.Minute)
	mon.Tick()
	got := fp.Calls()
	if len(got) != 2 || got[0] != "10.0.1.3=false" || got[1] != "10.0.1.3=true" {
		t.Fatalf("want off then on for pro6000-1's plug, got %v", got)
	}
	// Not again within the hour.
	lab.advance(30 * time.Minute)
	mon.Tick()
	if len(fp.Calls()) != 2 {
		t.Fatalf("cycled again within min_gap: %v", fp.Calls())
	}
}

func TestPowerCycleOnlyTheChosenMachineActs(t *testing.T) {
	mon, lab, fp := newPlugMonitor(t, "pro6000-2") // agni sorts first and is up, so agni cycles
	mon.Tick()
	lab.state["pro6000-1"] = StateNotResponding
	for i := 0; i < 25; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if len(fp.Calls()) != 0 {
		t.Fatalf("pro6000-2 cycled though agni should: %v", fp.Calls())
	}
}

func TestPowerCycleRespectsPauseDryRunAndPlugOff(t *testing.T) {
	// Paused: nothing.
	mon, lab, fp := newPlugMonitor(t, "agni")
	mon.Tick()
	mon.store.MergePause(Pause{Machine: "pro6000-1", SetAt: lab.t, Until: lab.t.Add(48 * time.Hour)})
	lab.state["pro6000-1"] = StateNotResponding
	for i := 0; i < 25; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if len(fp.Calls()) != 0 {
		t.Fatalf("cycled a paused machine: %v", fp.Calls())
	}

	// Dry run: logs only.
	mon, lab, fp = newPlugMonitor(t, "agni")
	mon.cfg.DryRun = true
	mon.Tick()
	lab.state["pro6000-1"] = StateNotResponding
	for i := 0; i < 25; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if len(fp.Calls()) != 0 || !eventsHave(mon, "would power-cycle") {
		t.Fatalf("dry run: calls %v", fp.Calls())
	}

	// Plug switched off by someone: left alone.
	mon, lab, fp = newPlugMonitor(t, "agni")
	fp.on["10.0.1.3"] = false
	mon.Tick()
	lab.state["pro6000-1"] = StateNotResponding
	for i := 0; i < 25; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if len(fp.Calls()) != 0 || !eventsHave(mon, "plug is switched off") {
		t.Fatalf("turned on a plug someone switched off: %v", fp.Calls())
	}
}

func TestPowerCycleDailyLimit(t *testing.T) {
	mon, lab, fp := newPlugMonitor(t, "agni")
	mon.Tick()
	lab.state["pro6000-1"] = StateNotResponding
	for i := 0; i < 6*60; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if n := len(fp.Calls()) / 2; n != 3 {
		t.Fatalf("want 3 cycles in 6 hours (max_per_day), got %d", n)
	}
	if !eventsHave(mon, "needs a person") {
		t.Fatal("no needs-a-person event after the limit")
	}
}

func TestPowerCycleOffMachineAfterWakes(t *testing.T) {
	mon, lab, fp := newPlugMonitor(t, "agni")
	mon.Tick()
	lab.state["pro6000-1"] = StateUnreachable
	for i := 0; i < 60; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if len(lab.woke) < 3 {
		t.Fatalf("want 3 wakes first, got %v", lab.woke)
	}
	if len(fp.Calls()) != 2 {
		t.Fatalf("want one cycle after 3 failed wakes, got %v", fp.Calls())
	}
}

func TestPowerCycleSkippedWhenIsolated(t *testing.T) {
	mon, lab, fp := newPlugMonitor(t, "agni")
	mon.Tick()
	for _, n := range []string{"pro6000-1", "pro6000-2", "far"} {
		lab.state[n] = StateUnreachable
	}
	for i := 0; i < 120; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if len(fp.Calls()) != 0 || !eventsHave(mon, "reaches no other machine") {
		t.Fatalf("cycled while reaching nobody: %v", fp.Calls())
	}
}

func TestManualPowerCycle(t *testing.T) {
	mon, _, fp := newPlugMonitor(t, "agni")
	mon.cfg.DryRun = true // a press by a person goes even in dry run
	if err := mon.ManualPowerCycle("agni", "josh"); err == nil {
		t.Fatal("a machine must not power-cycle itself")
	}
	if err := mon.ManualPowerCycle("pro6000-1", "josh"); err != nil {
		t.Fatal(err)
	}
	if len(fp.Calls()) != 2 {
		t.Fatalf("manual cycle calls: %v", fp.Calls())
	}
	mon.cfg.Features.PowerCycle = false
	if err := mon.ManualPowerCycle("pro6000-1", "josh"); err == nil {
		t.Fatal("cycled with features.power_cycle off")
	}
}

func TestPowerCycleRetriesTurningBackOn(t *testing.T) {
	fp := &flakyPlug{failOnsLeft: 2}
	if err := powerCycle(fp, &Plug{Address: "x"}, time.Second, func(time.Duration) {}); err != nil {
		t.Fatalf("should recover after retries: %v", err)
	}
	fp = &flakyPlug{failOnsLeft: 100}
	err := powerCycle(fp, &Plug{Address: "x"}, time.Second, func(time.Duration) {})
	if err == nil || !strings.Contains(err.Error(), "LEFT OFF") {
		t.Fatalf("want a loud left-off error, got %v", err)
	}
}

type flakyPlug struct {
	on          bool
	failOnsLeft int
}

func (f *flakyPlug) State(*Plug) (bool, error) { return f.on, nil }
func (f *flakyPlug) Set(_ *Plug, on bool) error {
	if on && f.failOnsLeft > 0 {
		f.failOnsLeft--
		return fmt.Errorf("dropped")
	}
	f.on = on
	return nil
}

func TestFeatureWakeOff(t *testing.T) {
	mon, lab := newTestMonitor(t, "agni")
	mon.cfg.Features.Wake = false
	mon.Tick()
	lab.state["pro6000-1"] = StateUnreachable
	for i := 0; i < 60; i++ {
		mon.Tick()
		lab.advance(time.Minute)
	}
	if len(lab.woke) != 0 {
		t.Fatalf("woke with features.wake off: %v", lab.woke)
	}
	if v := view(mon, "pro6000-1"); v.State != StateDown {
		t.Fatalf("still shows the machine as down: %s", v.State)
	}
	if err := mon.ManualWake("pro6000-1", "josh"); err == nil {
		t.Fatal("manual wake with features.wake off")
	}
}

func TestFeatureStatusPageAndButtonsOff(t *testing.T) {
	mon, _ := newTestMonitor(t, "agni")
	mon.cfg.Features.StatusPage = false
	mon.cfg.Features.Buttons = false
	srv := &Server{cfg: mon.cfg, mon: mon, store: mon.store, secret: mon.secret, password: []byte("pw"), client: http.DefaultClient}
	ts := httptest.NewServer(srv.routes())
	defer ts.Close()
	if r, _ := http.Get(ts.URL + "/"); r.StatusCode != 404 {
		t.Fatalf("status page served while off: %d", r.StatusCode)
	}
	if r, _ := http.Get(ts.URL + "/api/self"); r.StatusCode != 200 {
		t.Fatalf("machines' API must stay on: %d", r.StatusCode)
	}
	req, _ := http.NewRequest("POST", ts.URL+"/api/pause", strings.NewReader(`{"machine":"agni","for":"1h"}`))
	req.Header.Set("X-Labkeeper-Password", "pw")
	r, _ := http.DefaultClient.Do(req)
	if r.StatusCode != 403 {
		t.Fatalf("button worked while buttons off: %d", r.StatusCode)
	}
	// The command line (signed) still works.
	sreq, _ := signedRequest(mon.secret, "POST", ts.URL, "/api/pause", []byte(`{"machine":"agni","for":"1h"}`))
	if r, _ := http.DefaultClient.Do(sreq); r.StatusCode != 200 {
		t.Fatalf("signed pause failed with buttons off: %d", r.StatusCode)
	}
}

func TestConfigRejectsOldEnabledKey(t *testing.T) {
	var c Config
	c = defaultConfig()
	err := decodeStrict([]byte("health:\n  enabled: false\n"), &c)
	if err == nil || !strings.Contains(err.Error(), "features:") {
		t.Fatalf("want a hint about features:, got %v", err)
	}
	c = defaultConfig()
	if err := decodeStrict([]byte("features:\n  power_cycle: true\n  wake: false\n"), &c); err != nil {
		t.Fatal(err)
	}
	if !c.Features.PowerCycle || c.Features.Wake || !c.Features.Watchdog {
		t.Fatalf("features not merged with defaults: %+v", c.Features)
	}
}

func TestExampleConfigsLoad(t *testing.T) {
	for _, p := range []string{"packaging/config.example.yaml", "packaging/config.agni-nuc-pro6k.yaml"} {
		if _, err := loadConfig(p); err != nil {
			if strings.Contains(err.Error(), "no such file") {
				continue // the lab-specific file isn't in the public repo
			}
			t.Errorf("%s: %v", p, err)
		}
	}
}
