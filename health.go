package main

import (
	"bufio"
	"context"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type HealthStatus struct {
	OK           bool              `json:"ok"`
	Checks       map[string]string `json:"checks"` // name -> "ok" or the error
	FailingSince *time.Time        `json:"failing_since,omitempty"`
	RebootAt     *time.Time        `json:"reboot_at,omitempty"`
	Note         string            `json:"note,omitempty"`
}

// HealthWatcher reboots this machine cleanly when it has been unhealthy
// for too long. The hardware watchdog (set up by `labkeeper setup` through
// systemd) covers the case where the kernel itself is frozen; this covers
// the case where the kernel runs but the machine is useless, such as heavy
// memory thrashing or a dead SSH server.
type HealthWatcher struct {
	cfg    *Config
	self   string
	store  *Store
	mu     sync.Mutex
	status HealthStatus
	since  time.Time // zero when healthy
	// Only checks that have passed at least once since labkeeper started
	// count, so a machine with no SSH server isn't rebooted for that.
	passed map[string]bool
	reboot func() error
	now    func() time.Time
	uptime func() float64
}

func newHealthWatcher(cfg *Config, self string, st *Store) *HealthWatcher {
	return &HealthWatcher{cfg: cfg, self: self, store: st, reboot: cleanReboot, now: time.Now, uptime: uptimeSec, passed: map[string]bool{},
		status: HealthStatus{OK: true, Checks: map[string]string{}}}
}

func (h *HealthWatcher) Status() HealthStatus {
	h.mu.Lock()
	defer h.mu.Unlock()
	s := h.status
	s.Checks = map[string]string{}
	for k, v := range h.status.Checks {
		s.Checks[k] = v
	}
	return s
}

func checkSSHD(addr string, timeout time.Duration) error {
	c, err := net.DialTimeout("tcp", addr, timeout)
	if err != nil {
		return err
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(timeout))
	line, err := bufio.NewReader(c).ReadString('\n')
	if err != nil {
		return fmt.Errorf("no SSH banner: %w", err)
	}
	if !strings.HasPrefix(line, "SSH-") {
		return fmt.Errorf("unexpected banner %q", strings.TrimSpace(line))
	}
	return nil
}

func checkFork(timeout time.Duration) error {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	return exec.CommandContext(ctx, "/bin/true").Run()
}

func checkDisk(dir string, timeout time.Duration) error {
	done := make(chan error, 1)
	go func() {
		p := filepath.Join(dir, ".healthcheck")
		f, err := os.Create(p)
		if err != nil {
			done <- err
			return
		}
		_, err = f.WriteString(time.Now().String())
		if err == nil {
			err = f.Sync()
		}
		f.Close()
		done <- err
	}()
	select {
	case err := <-done:
		return err
	case <-time.After(timeout):
		return fmt.Errorf("disk write took over %s", timeout)
	}
}

func (h *HealthWatcher) runChecks() map[string]string {
	const t = 10 * time.Second
	res := map[string]string{}
	for _, name := range h.cfg.Health.Checks {
		var err error
		switch name {
		case "sshd":
			err = checkSSHD(h.cfg.Health.SSHAddress, t)
		case "fork":
			err = checkFork(t)
		case "disk":
			err = checkDisk(h.cfg.StateDir, t)
		}
		if err != nil {
			res[name] = err.Error()
		} else {
			res[name] = "ok"
		}
	}
	return res
}

// step runs one round of checks and decides whether to reboot.
func (h *HealthWatcher) step(results map[string]string) {
	now := h.now()
	h.mu.Lock()
	defer h.mu.Unlock()
	ok := true
	for k, v := range results {
		if v == "ok" {
			h.passed[k] = true
		} else if h.passed[k] {
			ok = false
		} else {
			results[k] = v + " (has never passed, so not counted)"
		}
	}
	h.status.Checks = results
	h.status.OK = ok
	h.status.Note = ""
	h.status.RebootAt = nil
	if ok {
		if !h.since.IsZero() {
			h.store.AddEvent(h.self, "health", "healthy again after %s", now.Sub(h.since).Round(time.Second))
		}
		h.since = time.Time{}
		h.status.FailingSince = nil
		return
	}
	if h.since.IsZero() {
		h.since = now
		h.store.AddEvent(h.self, "health", "health check failing: %s", failing(results))
	}
	since := h.since
	h.status.FailingSince = &since
	rebootAt := since.Add(h.cfg.Health.RebootAfter.Duration)
	h.status.RebootAt = &rebootAt
	if now.Before(rebootAt) {
		return
	}
	why := fmt.Sprintf("unhealthy for %s (%s)", now.Sub(since).Round(time.Second), failing(results))
	note, acted := h.rebootLocked(now, why)
	h.status.Note = note
	if acted && h.cfg.DryRun {
		// Pretend it happened so the log isn't flooded every 30 s.
		h.since = now
	}
}

// RequestReboot is how other watchers (the network watcher) ask for a
// reboot. The same pause, boot grace and limits apply.
func (h *HealthWatcher) RequestReboot(why string) (string, bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.rebootLocked(h.now(), why)
}

// rebootLocked reboots this machine unless a pause, the boot grace or the
// reboot limits stop it. It returns a note for the status page and whether
// it rebooted (in dry run: logged that it would have).
func (h *HealthWatcher) rebootLocked(now time.Time, why string) (string, bool) {
	if p, paused := h.store.PausedUntil(h.self, now); paused {
		return fmt.Sprintf("would reboot, but paused until %s", p.Until.Local().Format("Jan 2 15:04")), false
	}
	if up := time.Duration(h.uptime()) * time.Second; up < h.cfg.Health.BootGrace.Duration {
		return fmt.Sprintf("would reboot, but booted only %s ago", up.Round(time.Second)), false
	}
	var recent int
	var last time.Time
	for _, t := range h.store.HealthReboots() {
		if now.Sub(t) < 24*time.Hour {
			recent++
		}
		if t.After(last) {
			last = t
		}
	}
	if recent >= h.cfg.Health.MaxRebootsPerDay {
		return fmt.Sprintf("would reboot, but already rebooted %d times today; needs a person", recent), false
	}
	if !last.IsZero() && now.Sub(last) < h.cfg.Health.MinRebootGap.Duration {
		return "would reboot, but rebooted less than " + h.cfg.Health.MinRebootGap.String() + " ago", false
	}
	if h.cfg.DryRun {
		h.store.AddEvent(h.self, "dry-run", "would reboot: %s", why)
		return "dry run: would reboot now", true
	}
	h.store.AddEvent(h.self, "reboot", "rebooting: %s", why)
	h.store.RecordHealthReboot(now)
	go func() {
		if err := h.reboot(); err != nil {
			h.store.AddEvent(h.self, "reboot", "clean reboot failed: %v", err)
		}
	}()
	return "rebooting", true
}

func failing(r map[string]string) string {
	var parts []string
	for k, v := range r {
		if v != "ok" && !strings.HasSuffix(v, "not counted)") {
			parts = append(parts, k+": "+v)
		}
	}
	return strings.Join(parts, "; ")
}

func (h *HealthWatcher) Run(ctx context.Context) {
	if !h.cfg.Features.HealthReboot {
		h.mu.Lock()
		h.status.Note = "health reboots off (features.health_reboot)"
		h.mu.Unlock()
		return
	}
	t := time.NewTicker(h.cfg.Health.CheckEvery.Duration)
	defer t.Stop()
	for {
		h.step(h.runChecks())
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// cleanReboot asks systemd to reboot. If the machine is still running
// three minutes later (systemd itself stuck), it forces one through the
// kernel: sync disks, remount read-only, reboot.
func cleanReboot() error {
	err := exec.Command("systemctl", "reboot").Run()
	time.Sleep(3 * time.Minute)
	for _, c := range []string{"s", "u", "b"} {
		os.WriteFile("/proc/sysrq-trigger", []byte(c), 0)
		time.Sleep(2 * time.Second)
	}
	return err
}
