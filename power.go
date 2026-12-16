package main

import (
	"encoding/json"
	"fmt"
	"net"
	"time"
)

// Plug is a smart plug that a machine's power cord goes through.
type Plug struct {
	// Only "wiz" for now (WiZ plugs, local UDP API on port 38899).
	Type string `yaml:"type" json:"type"`
	// The plug's IP address. Give it a fixed address in the router.
	Address string `yaml:"address" json:"address"`
}

// PowerConfig controls power-cycling through smart plugs. It is used only
// when features.power_cycle is on, and only for machines with a plug.
type PowerConfig struct {
	// Cycle a machine that answers ping but nothing else for this long.
	// Its own watchdog and health reboot should have acted well before.
	NotRespondingAfter Duration `yaml:"not_responding_after"`
	// Cycle a machine that is still off after this many wakes.
	AfterWakes int `yaml:"after_wakes"`
	// When features.wake is off: cycle a machine that has been down this long.
	DownAfter Duration `yaml:"down_after"`
	// How long the plug stays off, so the power supply fully drains.
	OffFor Duration `yaml:"off_for"`
	// At most one automatic cycle per machine in this long.
	MinGap Duration `yaml:"min_gap"`
	// Stop automatic cycles of a machine after this many in 24 hours.
	MaxPerDay int `yaml:"max_per_day"`
	// How long to wait for the plug to answer each command.
	Timeout Duration `yaml:"timeout"`
}

// PlugDriver talks to plugs. Swapped out in tests.
type PlugDriver interface {
	State(p *Plug) (on bool, err error)
	Set(p *Plug, on bool) error
}

const wizPort = "38899"

type wizDriver struct{ timeout time.Duration }

// call sends one JSON command to a WiZ plug and returns its reply. UDP
// can drop packets, so it tries three times.
func (w wizDriver) call(p *Plug, req map[string]interface{}) (map[string]interface{}, error) {
	addr := p.Address
	if _, _, err := net.SplitHostPort(addr); err != nil {
		addr = net.JoinHostPort(addr, wizPort)
	}
	body, _ := json.Marshal(req)
	var lastErr error
	for try := 0; try < 3; try++ {
		c, err := net.DialTimeout("udp", addr, w.timeout)
		if err != nil {
			return nil, err
		}
		c.SetDeadline(time.Now().Add(w.timeout))
		if _, err = c.Write(body); err == nil {
			buf := make([]byte, 2048)
			var n int
			if n, err = c.Read(buf); err == nil {
				c.Close()
				var out map[string]interface{}
				if err := json.Unmarshal(buf[:n], &out); err != nil {
					return nil, fmt.Errorf("plug sent something that isn't JSON")
				}
				if e, ok := out["error"]; ok {
					return nil, fmt.Errorf("plug said: %v", e)
				}
				return out, nil
			}
		}
		c.Close()
		lastErr = err
	}
	return nil, fmt.Errorf("no answer from plug at %s (is Allow local communication on in the WiZ app?): %v", addr, lastErr)
}

func (w wizDriver) State(p *Plug) (bool, error) {
	out, err := w.call(p, map[string]interface{}{"method": "getPilot", "params": map[string]interface{}{}})
	if err != nil {
		return false, err
	}
	res, _ := out["result"].(map[string]interface{})
	on, ok := res["state"].(bool)
	if !ok {
		return false, fmt.Errorf("plug didn't say whether it is on")
	}
	return on, nil
}

func (w wizDriver) Set(p *Plug, on bool) error {
	out, err := w.call(p, map[string]interface{}{"method": "setPilot", "params": map[string]interface{}{"state": on}})
	if err != nil {
		return err
	}
	res, _ := out["result"].(map[string]interface{})
	if ok, _ := res["success"].(bool); !ok {
		return fmt.Errorf("plug didn't confirm")
	}
	return nil
}

// powerCycle turns a plug off, waits, and turns it back on, checking that
// it really is on again. It tries hard not to leave a machine without power.
func powerCycle(d PlugDriver, p *Plug, offFor time.Duration, sleep func(time.Duration)) error {
	if err := d.Set(p, false); err != nil {
		return fmt.Errorf("turning plug off: %w", err)
	}
	sleep(offFor)
	var err error
	for try := 0; try < 10; try++ {
		if err = d.Set(p, true); err == nil {
			if on, e := d.State(p); e == nil && on {
				return nil
			} else if e != nil {
				err = e
			} else {
				err = fmt.Errorf("plug still reads off")
			}
		}
		sleep(3 * time.Second)
	}
	return fmt.Errorf("PLUG MAY BE LEFT OFF, turning it back on failed: %w", err)
}

// cyclerLocked picks which machine power-cycles target: the first live
// machine by name other than the target. Plugs are reached by IP, so
// unlike wakes this doesn't need the same subnet.
func (mon *Monitor) cyclerLocked(target *Machine) string {
	for _, m := range mon.cfg.Machines {
		if m.Name == target.Name {
			continue
		}
		st := mon.peers[m.Name].view.State
		if st == StateSelf || st == StateUp {
			return m.Name
		}
	}
	return ""
}

// readPlugs asks every plug whether it is on. Call it without the lock held.
func (mon *Monitor) readPlugs() map[string]string {
	out := map[string]string{}
	if !mon.cfg.Features.PowerCycle || mon.plugs == nil {
		return out
	}
	type r struct{ name, s string }
	ch := make(chan r)
	n := 0
	for i := range mon.cfg.Machines {
		m := &mon.cfg.Machines[i]
		if m.Plug == nil {
			continue
		}
		n++
		go func() {
			on, err := mon.plugs.State(m.Plug)
			s := "off"
			switch {
			case err != nil:
				s = "no answer: " + err.Error()
			case on:
				s = "on"
			}
			ch <- r{m.Name, s}
		}()
	}
	for ; n > 0; n-- {
		x := <-ch
		out[x.name] = x.s
	}
	return out
}

// cycleReasonLocked says why target should be power-cycled now, or "".
func (mon *Monitor) cycleReasonLocked(m *Machine, ps *peerState, now time.Time) string {
	pc := mon.cfg.Power
	v := &ps.view
	switch {
	case v.State == StateNotResponding && !ps.quietSince.IsZero() && now.Sub(ps.quietSince) >= pc.NotRespondingAfter.Duration:
		return fmt.Sprintf("answers ping but nothing else for %s", now.Sub(ps.quietSince).Round(time.Minute))
	case v.State == StateDown && mon.cfg.Features.Wake && v.Wakes >= pc.AfterWakes:
		return fmt.Sprintf("still off after %d wakes", v.Wakes)
	case v.State == StateDown && !mon.cfg.Features.Wake && now.Sub(ps.quietSince) >= pc.DownAfter.Duration:
		return fmt.Sprintf("no answer for %s", now.Sub(ps.quietSince).Round(time.Minute))
	}
	return ""
}

// decideCyclesLocked picks the machines this agent should power-cycle now.
func (mon *Monitor) decideCyclesLocked(now time.Time) (todo []*Machine, alerts []string) {
	if !mon.cfg.Features.PowerCycle {
		return nil, nil
	}
	pc := mon.cfg.Power
	// If this machine reaches none of the others, the problem is more
	// likely its own network than every other machine at once.
	others, reached := 0, 0
	for name, ps := range mon.peers {
		if name == mon.self {
			continue
		}
		others++
		switch ps.view.State {
		case StateUp, StateAgentDown, StateNotResponding:
			reached++
		}
	}
	if others >= 2 && reached == 0 {
		if !mon.isolatedNoted {
			mon.isolatedNoted = true
			mon.store.AddEvent(mon.self, "power", "reaches no other machine, so it won't power-cycle anyone (its own network may be down)")
		}
		return nil, nil
	}
	mon.isolatedNoted = false
	if mon.net != nil && mon.cfg.Features.NetworkRecovery {
		if st := mon.net.Status(); st.FailingSince != nil {
			return nil, nil
		}
	}
	for i := range mon.cfg.Machines {
		m := &mon.cfg.Machines[i]
		if m.Plug == nil || m.Name == mon.self {
			continue
		}
		ps := mon.peers[m.Name]
		v := &ps.view
		why := mon.cycleReasonLocked(m, ps, now)
		if why == "" || v.Paused != nil {
			continue
		}
		if mon.cyclerLocked(m) != mon.self {
			continue
		}
		if v.Plug == "off" {
			if !ps.plugOffNoted {
				ps.plugOffNoted = true
				mon.store.AddEvent(m.Name, "power", "%s, but its plug is switched off; leaving it off (someone may have turned it off on purpose)", why)
			}
			continue
		}
		var recent int
		var last time.Time
		for _, t := range ps.cycles {
			if now.Sub(t) < 24*time.Hour {
				recent++
			}
			if t.After(last) {
				last = t
			}
		}
		if !last.IsZero() && now.Sub(last) < pc.MinGap.Duration {
			continue
		}
		if recent >= pc.MaxPerDay {
			if !ps.cycleLimitNoted {
				ps.cycleLimitNoted = true
				msg := fmt.Sprintf("%s %s, but it was already power-cycled %d times today; needs a person.", m.Name, why, recent)
				mon.store.AddEvent(m.Name, "attention", "%s", msg)
				alerts = append(alerts, msg)
			}
			continue
		}
		ps.cycles = append(ps.cycles, now)
		if mon.cfg.DryRun {
			mon.store.AddEvent(m.Name, "dry-run", "would power-cycle through its plug at %s: %s", m.Plug.Address, why)
			continue
		}
		mon.store.AddEvent(m.Name, "power", "power-cycling through its plug at %s: %s", m.Plug.Address, why)
		alerts = append(alerts, fmt.Sprintf("power-cycling %s through its plug: %s", m.Name, why))
		todo = append(todo, m)
	}
	return todo, alerts
}

func (mon *Monitor) runCycle(m *Machine, by string) {
	err := powerCycle(mon.plugs, m.Plug, mon.cfg.Power.OffFor.Duration, mon.sleep)
	if err != nil {
		msg := fmt.Sprintf("power cycle of %s failed: %v", m.Name, err)
		mon.store.AddEvent(m.Name, "attention", "%s", msg)
		mon.alert(msg)
		return
	}
	mon.store.AddEvent(m.Name, "power", "power cycle done (%s); plug is on again", by)
}

// ManualPowerCycle cycles a machine's plug because a person asked. Like a
// wake by hand, it goes even in dry run and even while paused.
func (mon *Monitor) ManualPowerCycle(name, by string) error {
	if !mon.cfg.Features.PowerCycle {
		return fmt.Errorf("power cycling is off (features.power_cycle)")
	}
	m := mon.cfg.machine(name)
	if m == nil {
		return fmt.Errorf("no machine %q", name)
	}
	if m.Plug == nil {
		return fmt.Errorf("%s has no plug in the config", name)
	}
	if m.Name == mon.self {
		return fmt.Errorf("%s can't power-cycle itself (it couldn't turn its plug back on); use another machine's page", name)
	}
	mon.store.AddEvent(m.Name, "power", "power cycle asked for by hand (%s)", by)
	mon.spawn(func() { mon.runCycle(m, "by hand, "+by) })
	return nil
}
