package main

import (
	"context"
	"encoding/hex"
	"fmt"
	"net"
	"os"
	"os/exec"
	"strings"
	"sync"
	"time"
)

// NetworkConfig covers a machine that stays on but loses its network, so
// nobody can SSH in and the other machines see it as down. Wake-on-LAN
// can't help there, because the machine is already on.
type NetworkConfig struct {
	CheckEvery Duration `yaml:"check_every"`
	// Tried by TCP after the gateway ping. The network counts as working
	// when the gateway, any of these, or any other lab machine answers, so
	// an outage beyond the router never restarts anything.
	Targets []string `yaml:"targets"`
	// Restart networking after this long with no network (0 = never).
	// It tries twice: at restart_after and at twice restart_after.
	RestartAfter Duration `yaml:"restart_after"`
	// Reboot after this long with no network (0 = never). The health
	// limits apply: not in the boot grace, not while paused, at most
	// once per min_reboot_gap and max_reboots_per_day.
	RebootAfter Duration `yaml:"reboot_after"`
	// "auto" restarts NetworkManager, else systemd-networkd, else runs
	// netplan apply. Anything else is run with sh -c.
	RestartCommand string `yaml:"restart_command"`
}

type NetStatus struct {
	OK           bool       `json:"ok"`
	Interface    string     `json:"interface,omitempty"`
	Gateway      string     `json:"gateway,omitempty"`
	WiFi         bool       `json:"wifi,omitempty"`
	Detail       string     `json:"detail,omitempty"`
	FailingSince *time.Time `json:"failing_since,omitempty"`
	RestartAt    *time.Time `json:"restart_at,omitempty"`
	RebootAt     *time.Time `json:"reboot_at,omitempty"`
	Restarts     int        `json:"restarts,omitempty"`
	Note         string     `json:"note,omitempty"`
}

type netProbe struct {
	OK      bool
	Iface   string
	Gateway string
	WiFi    bool
	Detail  string
}

type NetWatcher struct {
	cfg    *Config
	self   string
	store  *Store
	health *HealthWatcher

	mu       sync.Mutex
	status   NetStatus
	since    time.Time // zero when the network works
	passed   bool      // the network has worked at least once since start
	restarts int       // restarts in the current outage

	now     func() time.Time
	restart func() (string, error)
	// Inputs to the check, swappable in tests.
	routeFn func() (iface, gw string)
	pingFn  func(ip string) bool
	dialFn  func(addr string) bool
	peersFn func() int // lab machines that answered on the last round
}

func newNetWatcher(cfg *Config, self string, st *Store, h *HealthWatcher, peers func() int) *NetWatcher {
	n := &NetWatcher{cfg: cfg, self: self, store: st, health: h, now: time.Now,
		status: NetStatus{OK: true}, routeFn: defaultRoute, pingFn: pingOnce, peersFn: peers}
	n.dialFn = func(addr string) bool {
		c, err := net.DialTimeout("tcp", addr, 4*time.Second)
		if err != nil {
			return false
		}
		c.Close()
		return true
	}
	n.restart = func() (string, error) { return restartNetworking(cfg.Network.RestartCommand) }
	return n
}

func (n *NetWatcher) Status() NetStatus {
	if n == nil {
		return NetStatus{OK: true, Note: "network recovery off (features.network_recovery)"}
	}
	n.mu.Lock()
	defer n.mu.Unlock()
	return n.status
}

// defaultRoute reads the IPv4 default route from /proc/net/route.
func defaultRoute() (string, string) {
	b, err := os.ReadFile("/proc/net/route")
	if err != nil {
		return "", ""
	}
	for _, line := range strings.Split(string(b), "\n")[1:] {
		f := strings.Fields(line)
		if len(f) < 4 || f[1] != "00000000" {
			continue
		}
		raw, err := hex.DecodeString(f[2])
		if err != nil || len(raw) != 4 {
			continue
		}
		// The kernel prints it little-endian.
		return f[0], net.IPv4(raw[3], raw[2], raw[1], raw[0]).String()
	}
	return "", ""
}

func isWiFi(iface string) bool {
	if iface == "" {
		return false
	}
	_, err := os.Stat("/sys/class/net/" + iface + "/wireless")
	return err == nil
}

func pingOnce(ip string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	return exec.CommandContext(ctx, "ping", "-n", "-c", "1", "-W", "3", ip).Run() == nil
}

func (n *NetWatcher) probe() netProbe {
	iface, gw := n.routeFn()
	p := netProbe{Iface: iface, Gateway: gw, WiFi: isWiFi(iface)}
	var tried []string
	if gw == "" {
		tried = append(tried, "no default route")
	} else if n.pingFn(gw) {
		p.OK, p.Detail = true, "gateway "+gw+" answers"
		return p
	} else {
		tried = append(tried, "gateway "+gw+" doesn't answer ping")
	}
	if peers := n.peersFn(); peers > 0 {
		p.OK, p.Detail = true, fmt.Sprintf("%d lab machine(s) answer", peers)
		return p
	}
	tried = append(tried, "no lab machine answers")
	for _, t := range n.cfg.Network.Targets {
		if n.dialFn(t) {
			p.OK, p.Detail = true, t+" answers"
			return p
		}
	}
	if len(n.cfg.Network.Targets) > 0 {
		tried = append(tried, strings.Join(n.cfg.Network.Targets, ", ")+" don't answer")
	}
	p.Detail = strings.Join(tried, "; ")
	return p
}

// step takes one check result and decides whether to restart networking
// or reboot.
func (n *NetWatcher) step(p netProbe) {
	now := n.now()
	n.mu.Lock()
	n.status.Interface, n.status.Gateway, n.status.WiFi, n.status.Detail = p.Iface, p.Gateway, p.WiFi, p.Detail
	n.status.OK = p.OK
	n.status.Note = ""
	n.status.RestartAt, n.status.RebootAt = nil, nil
	if p.OK {
		if !n.since.IsZero() {
			n.store.AddEvent(n.self, "network", "network back after %s (%s)", now.Sub(n.since).Round(time.Second), p.Detail)
		}
		n.passed, n.since, n.restarts = true, time.Time{}, 0
		n.status.FailingSince, n.status.Restarts = nil, 0
		n.mu.Unlock()
		return
	}
	if !n.passed {
		n.status.Note = "the network hasn't worked since labkeeper started, so this isn't counted"
		n.mu.Unlock()
		return
	}
	if n.since.IsZero() {
		n.since = now
		n.store.AddEvent(n.self, "network", "network lost: %s", p.Detail)
	}
	since := n.since
	n.status.FailingSince = &since
	cfg := n.cfg.Network
	out := now.Sub(since).Round(time.Second)
	var restartAt, rebootAt time.Time
	if cfg.RestartAfter.Duration > 0 && n.restarts < 2 {
		restartAt = since.Add(cfg.RestartAfter.Duration * time.Duration(n.restarts+1))
		n.status.RestartAt = &restartAt
	}
	if cfg.RebootAfter.Duration > 0 {
		rebootAt = since.Add(cfg.RebootAfter.Duration)
		n.status.RebootAt = &rebootAt
	}
	paused, pausedUntil := false, time.Time{}
	if pz, ok := n.store.PausedUntil(n.self, now); ok {
		paused, pausedUntil = true, pz.Until
	}
	doRestart := !restartAt.IsZero() && !now.Before(restartAt)
	if doRestart && paused {
		n.status.Note = "would restart networking, but paused until " + pausedUntil.Local().Format("Jan 2 15:04")
		doRestart = false
	}
	if doRestart {
		n.restarts++
		n.status.Restarts = n.restarts
		if n.cfg.DryRun {
			n.status.Note = "dry run: would restart networking now"
			n.store.AddEvent(n.self, "dry-run", "would restart networking: no network for %s (%s)", out, p.Detail)
		} else {
			n.status.Note = "restarting networking"
			n.store.AddEvent(n.self, "network", "restarting networking (try %d): no network for %s (%s)", n.restarts, out, p.Detail)
			go func() {
				if msg, err := n.restart(); err != nil {
					n.store.AddEvent(n.self, "network", "restarting networking failed: %v %s", err, msg)
				} else {
					n.store.AddEvent(n.self, "network", "networking restarted: %s", msg)
				}
			}()
		}
	}
	doReboot := !rebootAt.IsZero() && !now.Before(rebootAt)
	n.mu.Unlock()
	if !doReboot {
		return
	}
	// The health watcher applies the pause, boot grace and reboot limits.
	note, acted := n.health.RequestReboot(fmt.Sprintf("no network for %s (%s)", out, p.Detail))
	n.mu.Lock()
	n.status.Note = note
	if acted && n.cfg.DryRun {
		// Start the clock again so a dry run logs this once per outage
		// cycle, not every 30 s.
		n.since, n.restarts = now, 0
	}
	n.mu.Unlock()
}

func (n *NetWatcher) Run(ctx context.Context) {
	if !n.cfg.Features.NetworkRecovery {
		n.mu.Lock()
		n.status.Note = "network recovery off (features.network_recovery)"
		n.mu.Unlock()
		return
	}
	t := time.NewTicker(n.cfg.Network.CheckEvery.Duration)
	defer t.Stop()
	for {
		n.step(n.probe())
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

func restartNetworking(command string) (string, error) {
	run := func(name string, args ...string) (string, error) {
		ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
		defer cancel()
		b, err := exec.CommandContext(ctx, name, args...).CombinedOutput()
		return strings.TrimSpace(name + " " + strings.Join(args, " ") + " " + string(b)), err
	}
	if command != "" && command != "auto" {
		return run("sh", "-c", command)
	}
	switch {
	case output("systemctl", "is-active", "NetworkManager") == "active":
		return run("systemctl", "restart", "NetworkManager")
	case output("systemctl", "is-active", "systemd-networkd") == "active":
		return run("systemctl", "restart", "systemd-networkd")
	default:
		return run("netplan", "apply")
	}
}
