package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os/exec"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	StateSelf          = "self"
	StateUp            = "up"
	StateAgentDown     = "agent-down"     // SSH answers, labkeeper doesn't
	StateNotResponding = "not-responding" // answers ping only: probably frozen
	StateUnreachable   = "unreachable"    // nothing answers yet
	StateDown          = "down"           // nothing answered for down_after: off or asleep
	StateUnknown       = "unknown"        // not probed yet
)

type PeerView struct {
	Name           string     `json:"name"`
	Note           string     `json:"note,omitempty"`
	MAC            string     `json:"mac"`
	Address        string     `json:"address"`
	State          string     `json:"state"`
	Detail         string     `json:"detail,omitempty"`
	LastSeen       *time.Time `json:"last_seen,omitempty"`
	QuietSince     *time.Time `json:"quiet_since,omitempty"`
	Info           *SelfInfo  `json:"info,omitempty"`
	Wakes          int        `json:"wakes"`
	LastWake       *time.Time `json:"last_wake,omitempty"`
	NextWake       *time.Time `json:"next_wake,omitempty"`
	Sender         string     `json:"sender,omitempty"`
	NeedsAttention bool       `json:"needs_attention"`
	// SSH is whether this machine's SSH server answers at the configured
	// address, as seen from the machine showing the page.
	SSH    string `json:"ssh,omitempty"`
	Paused *Pause `json:"paused,omitempty"`
	// Plug is the smart plug's state when the machine has one and
	// power cycling is on: "on", "off" or "no answer: ...".
	Plug string `json:"plug,omitempty"`
}

type peerState struct {
	view       PeerView
	quietSince time.Time // first failed probe of this outage
	nextWake   time.Time
	attention  bool
	// Power cycles this agent did or would have done (dry run).
	cycles          []time.Time
	plugOffNoted    bool
	cycleLimitNoted bool
}

type Monitor struct {
	cfg    *Config
	self   string
	store  *Store
	health *HealthWatcher
	net    *NetWatcher
	wdog   *Watchdog
	slow   *slowInfo
	secret []byte
	alert  func(string)
	client *http.Client

	mu    sync.Mutex
	peers map[string]*peerState
	now   func() time.Time
	// For tests.
	probeFn func(m *Machine) (string, string, *SelfInfo)
	wakeFn  func(m *Machine) error
	plugs   PlugDriver
	sleep   func(time.Duration)
	spawn   func(func()) // runs slow work; tests run it inline
	// Set when this agent last skipped cycles because it reached no peers.
	isolatedNoted bool
}

func newMonitor(cfg *Config, self string, st *Store, h *HealthWatcher, secret []byte) *Monitor {
	mon := &Monitor{cfg: cfg, self: self, store: st, health: h, slow: &slowInfo{}, secret: secret,
		client: &http.Client{Timeout: cfg.Peer.ProbeTimeout.Duration},
		peers:  map[string]*peerState{}, now: time.Now}
	mon.probeFn = mon.probe
	mon.wakeFn = func(m *Machine) error { return sendWake(m, cfg.Peer.WolPort) }
	mon.alert = func(string) {}
	mon.plugs = wizDriver{timeout: cfg.Power.Timeout.Duration}
	mon.sleep = time.Sleep
	mon.spawn = func(f func()) { go f() }
	for i := range cfg.Machines {
		m := &cfg.Machines[i]
		st := StateUnknown
		if m.Name == self {
			st = StateSelf
		}
		mon.peers[m.Name] = &peerState{view: PeerView{Name: m.Name, Note: m.Note, MAC: m.MAC, Address: m.Address, State: st}}
	}
	return mon
}

// SelfInfo builds this machine's report.
func (mon *Monitor) SelfInfo() SelfInfo {
	tot, av := meminfo()
	df, dt := diskFree("/")
	gpus, wol, nic, wd := mon.slow.get()
	host, _ := osHostname()
	var load float64
	if l := readFloatFields("/proc/loadavg"); len(l) > 0 {
		load = l[0]
	}
	var pauses []Pause
	for _, p := range mon.store.Pauses() {
		pauses = append(pauses, p)
	}
	sort.Slice(pauses, func(i, j int) bool { return pauses[i].Machine < pauses[j].Machine })
	return SelfInfo{Name: mon.self, Hostname: host, Version: version, DryRun: mon.cfg.DryRun, Time: time.Now().UTC(),
		UptimeSec: uptimeSec(), Load1: load, CPUs: procCount(), MemTotalMB: tot, MemAvailMB: av,
		DiskFreeGB: df, DiskTotalGB: dt, GPUs: gpus, WakeOnLAN: wol, NIC: nic, Watchdog: wd + "; " + mon.wdogStatus(),
		Health: mon.health.Status(), Network: mon.net.Status(), Pauses: pauses, Addresses: lanAddresses()}
}

// ReachablePeers counts the other lab machines that answered anything on
// the last round. The network watcher uses it: if they answer, this
// machine's network works.
func (mon *Monitor) ReachablePeers() int {
	mon.mu.Lock()
	defer mon.mu.Unlock()
	n := 0
	for name, p := range mon.peers {
		if name == mon.self {
			continue
		}
		switch p.view.State {
		case StateUp, StateAgentDown, StateNotResponding:
			n++
		}
	}
	return n
}

func hostPort(addr, port string) string {
	if h, _, err := net.SplitHostPort(addr); err == nil {
		return net.JoinHostPort(h, port)
	}
	return net.JoinHostPort(addr, port)
}

func hostOnly(addr string) string {
	if h, _, err := net.SplitHostPort(addr); err == nil {
		return h
	}
	return addr
}

func (mon *Monitor) wdogStatus() string {
	if mon.wdog == nil {
		return "not armed"
	}
	return mon.wdog.Status()
}

// sshProbe returns "" when SSH answers with a banner, otherwise why not.
func sshProbe(addr string, timeout time.Duration) string {
	if err := checkSSHD(hostPort(addr, "22"), timeout); err != nil {
		return "SSH not answering at " + hostOnly(addr) + ": " + err.Error()
	}
	return ""
}

// probe asks a peer's agent for its report, then falls back to SSH and ping.
func (mon *Monitor) probe(m *Machine) (state, detail string, info *SelfInfo) {
	resp, err := mon.client.Get(mon.cfg.agentURL(m) + "/api/self")
	if err == nil {
		defer resp.Body.Close()
		var si SelfInfo
		if resp.StatusCode == 200 && json.NewDecoder(resp.Body).Decode(&si) == nil {
			return StateUp, sshProbe(m.Address, mon.cfg.Peer.ProbeTimeout.Duration), &si
		}
		return StateAgentDown, fmt.Sprintf("agent answered %s", resp.Status), nil
	}
	t := mon.cfg.Peer.ProbeTimeout.Duration
	if c, err := net.DialTimeout("tcp", hostPort(m.Address, "22"), t); err == nil {
		c.Close()
		return StateAgentDown, "SSH answers but labkeeper doesn't", nil
	}
	secs := strconv.Itoa(int(t.Seconds()))
	if secs == "0" {
		secs = "1"
	}
	if exec.Command("ping", "-c", "1", "-W", secs, hostOnly(m.Address)).Run() == nil {
		return StateNotResponding, "answers ping only; probably frozen", nil
	}
	return StateUnreachable, "no answer", nil
}

// Tick probes every peer once and acts on the results.
func (mon *Monitor) Tick() {
	var mu sync.Mutex
	var wg sync.WaitGroup
	res := map[string]probeResult{}
	for i := range mon.cfg.Machines {
		m := &mon.cfg.Machines[i]
		if m.Name == mon.self {
			continue
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			s, d, info := mon.probeFn(m)
			mu.Lock()
			res[m.Name] = probeResult{s, d, info}
			mu.Unlock()
		}()
	}
	var plugStates map[string]string
	wg.Add(1)
	go func() { defer wg.Done(); plugStates = mon.readPlugs() }()
	wg.Wait()
	mon.mu.Lock()
	for name, ps := range mon.peers {
		ps.view.Plug = plugStates[name]
	}
	mon.mu.Unlock()
	for name, r := range res {
		if r.info == nil {
			continue
		}
		for _, p := range r.info.Pauses {
			if mon.store.MergePause(p) {
				mon.store.AddEvent(p.Machine, "pause", "learned from %s: %s", name, describePause(p, mon.now()))
			}
		}
	}
	mon.apply(res)
}

type probeResult struct {
	state, detail string
	info          *SelfInfo
}

func describePause(p Pause, now time.Time) string {
	if !p.Active(now) {
		return "resumed"
	}
	s := "paused until " + p.Until.Local().Format("Mon Jan 2 15:04")
	if p.Reason != "" {
		s += " (" + p.Reason + ")"
	}
	if p.By != "" {
		s += " by " + p.By
	}
	return s
}

// wakeInterval is the wait after the n-th wake (n starts at 1).
func (mon *Monitor) wakeInterval(n int) time.Duration {
	b := mon.cfg.Peer.WakeBackoff
	if n-1 < len(b) {
		return b[n-1].Duration
	}
	return mon.cfg.Peer.WakeMaxInterval.Duration
}

// sender picks which machine sends the wake for target: the first live
// machine, sorted by name, that shares the target's subnet.
func (mon *Monitor) senderLocked(target *Machine) string {
	for _, m := range mon.cfg.Machines { // already sorted by name
		if m.Name == target.Name || m.Broadcast != target.Broadcast {
			continue
		}
		st := mon.peers[m.Name].view.State
		if st == StateSelf || st == StateUp {
			return m.Name
		}
	}
	return ""
}

func (mon *Monitor) apply(res map[string]probeResult) {
	now := mon.now()
	mon.mu.Lock()
	// First record what we saw, so the sender choice uses fresh states.
	for name, r := range res {
		ps := mon.peers[name]
		v := &ps.view
		v.Detail = r.detail
		if r.state == StateUp {
			v.Detail = ""
		}
		switch r.state {
		case StateUp:
			if v.State == StateDown || v.State == StateUnreachable || v.State == StateNotResponding {
				gone := ""
				if !ps.quietSince.IsZero() {
					gone = fmt.Sprintf(" after %s", now.Sub(ps.quietSince).Round(time.Second))
				}
				woke := ""
				if v.Wakes > 0 {
					woke = fmt.Sprintf(", %d wake(s) sent", v.Wakes)
				}
				mon.store.AddEvent(name, "back", "back online%s%s", gone, woke)
			}
			t := now
			ssh := "ok"
			if r.detail != "" {
				ssh = r.detail
			}
			if v.State == StateUp && v.SSH == "ok" && ssh != "ok" {
				mon.store.AddEvent(name, "ssh", "on, but %s", ssh)
			}
			if v.State == StateUp && v.SSH != "ok" && v.SSH != "" && ssh == "ok" {
				mon.store.AddEvent(name, "ssh", "SSH answering again")
			}
			if v.Info != nil && r.info != nil && strings.Join(v.Info.Addresses, ",") != strings.Join(r.info.Addresses, ",") {
				mon.store.AddEvent(name, "address", "addresses changed from %s to %s", strings.Join(v.Info.Addresses, ", "), strings.Join(r.info.Addresses, ", "))
			}
			v.SSH = ssh
			v.State, v.Info, v.LastSeen = StateUp, r.info, &t
			ps.quietSince, ps.nextWake, ps.attention = time.Time{}, time.Time{}, false
			ps.plugOffNoted, ps.cycleLimitNoted = false, false
			v.Wakes, v.LastWake, v.NextWake, v.QuietSince, v.Sender, v.NeedsAttention = 0, nil, nil, nil, "", false
		case StateAgentDown:
			if v.State != StateAgentDown {
				mon.store.AddEvent(name, "agent", "machine is on but labkeeper isn't answering")
			}
			v.State = StateAgentDown
			ps.quietSince, ps.nextWake = time.Time{}, time.Time{}
			v.QuietSince, v.NextWake, v.Sender = nil, nil, ""
		default: // not-responding or unreachable
			if ps.quietSince.IsZero() {
				ps.quietSince = now
			}
			q := ps.quietSince
			v.QuietSince = &q
			if r.state == StateNotResponding {
				v.State = StateNotResponding
			} else if now.Sub(ps.quietSince) >= mon.cfg.Peer.DownAfter.Duration {
				if v.State != StateDown {
					mon.store.AddEvent(name, "down", "no answer for %s: off or asleep", now.Sub(ps.quietSince).Round(time.Second))
				}
				v.State = StateDown
			} else {
				v.State = StateUnreachable
			}
		}
	}
	// Then decide about wakes.
	var toWake []*Machine
	var alerts []string
	for i := range mon.cfg.Machines {
		m := &mon.cfg.Machines[i]
		ps := mon.peers[m.Name]
		v := &ps.view
		if p, ok := mon.store.PausedUntil(m.Name, now); ok {
			pp := p
			v.Paused = &pp
		} else {
			v.Paused = nil
		}
		if v.State == StateNotResponding && now.Sub(ps.quietSince) > 15*time.Minute && !ps.attention && v.Paused == nil {
			ps.attention, v.NeedsAttention = true, true
			fix := "Needs a person or a smart plug."
			if mon.cfg.Features.PowerCycle && m.Plug != nil {
				fix = fmt.Sprintf("Its plug will power-cycle it at %s.", mon.cfg.Power.NotRespondingAfter.Duration)
			}
			msg := fmt.Sprintf("%s answers ping but nothing else for %s; its watchdog should have rebooted it. %s", m.Name, now.Sub(ps.quietSince).Round(time.Minute), fix)
			mon.store.AddEvent(m.Name, "attention", "%s", msg)
			alerts = append(alerts, msg)
		}
		if v.State != StateDown || !mon.cfg.Features.Wake {
			v.Sender, v.NextWake = "", nil
			continue
		}
		v.Sender = mon.senderLocked(m)
		if v.Paused != nil {
			v.NextWake = nil
			continue
		}
		if ps.nextWake.IsZero() {
			ps.nextWake = now
		}
		if now.Before(ps.nextWake) {
			nw := ps.nextWake
			v.NextWake = &nw
			continue
		}
		// A wake is due. Everyone advances the schedule; only the sender sends.
		v.Wakes++
		t := now
		v.LastWake = &t
		ps.nextWake = now.Add(mon.wakeInterval(v.Wakes))
		nw := ps.nextWake
		v.NextWake = &nw
		switch {
		case v.Sender == "":
			mon.store.AddEvent(m.Name, "wake", "wake %d due, but no live machine shares its subnet", v.Wakes)
		case v.Sender != mon.self:
			// Someone else sends this one.
		case mon.cfg.DryRun:
			mon.store.AddEvent(m.Name, "dry-run", "would send wake %d to %s via %s", v.Wakes, m.MAC, m.Broadcast)
		default:
			toWake = append(toWake, m)
		}
		if v.Wakes >= mon.cfg.Peer.EscalateAfterWakes && !ps.attention {
			ps.attention, v.NeedsAttention = true, true
			msg := fmt.Sprintf("%s is still off after %d wakes. Check its power, cable and BIOS settings.", m.Name, v.Wakes)
			mon.store.AddEvent(m.Name, "attention", "%s", msg)
			if v.Sender == mon.self {
				alerts = append(alerts, msg)
			}
		}
	}
	toCycle, cycleAlerts := mon.decideCyclesLocked(now)
	alerts = append(alerts, cycleAlerts...)
	mon.mu.Unlock()
	for _, m := range toCycle {
		m := m
		mon.spawn(func() { mon.runCycle(m, "automatic") })
	}
	for _, m := range toWake {
		if err := mon.wakeFn(m); err != nil {
			mon.store.AddEvent(m.Name, "wake", "sending wake failed: %v", err)
		} else {
			mon.store.AddEvent(m.Name, "wake", "sent wake to %s via %s", m.MAC, m.Broadcast)
		}
	}
	for _, a := range alerts {
		mon.alert(a)
	}
}

// Views returns the cluster as this agent sees it, including itself.
func (mon *Monitor) Views() []PeerView {
	si := mon.SelfInfo()
	now := mon.now()
	mon.mu.Lock()
	defer mon.mu.Unlock()
	var out []PeerView
	for _, m := range mon.cfg.Machines {
		v := mon.peers[m.Name].view
		if m.Name == mon.self {
			t := now
			v.Info, v.LastSeen = &si, &t
			v.SSH = si.Health.Checks["sshd"]
		}
		if p, ok := mon.store.PausedUntil(m.Name, now); ok {
			pp := p
			v.Paused = &pp
		}
		out = append(out, v)
	}
	return out
}

// ManualWake sends a wake now because a person asked. It goes even in
// dry run, and from this machine even if another would normally send.
func (mon *Monitor) ManualWake(name, by string) error {
	if !mon.cfg.Features.Wake {
		return fmt.Errorf("waking is off (features.wake)")
	}
	m := mon.cfg.machine(name)
	if m == nil {
		return fmt.Errorf("no machine %q", name)
	}
	if m.Name == mon.self {
		return fmt.Errorf("%s can't wake itself", name)
	}
	selfM := mon.cfg.machine(mon.self)
	if selfM.Broadcast != m.Broadcast {
		return fmt.Errorf("%s is on another subnet (%s) than %s (%s); ask a machine on its subnet", name, m.Broadcast, mon.self, selfM.Broadcast)
	}
	if err := mon.wakeFn(m); err != nil {
		return err
	}
	mon.store.AddEvent(name, "wake", "wake sent by hand (%s)", by)
	return nil
}

func (mon *Monitor) Run(ctx context.Context) {
	t := time.NewTicker(mon.cfg.Peer.CheckEvery.Duration)
	defer t.Stop()
	for {
		mon.Tick()
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}
