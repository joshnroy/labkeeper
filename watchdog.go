package main

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

// Linux watchdog ioctls (linux/watchdog.h).
const (
	wdiocKeepalive  = 0x80045705
	wdiocSetTimeout = 0xC0045706
	wdiocGetTimeout = 0x80045707
)

type WatchdogConfig struct {
	Device  string   `yaml:"device"`
	Timeout Duration `yaml:"timeout"`
	// Kernel module for the chip. "auto" picks iTCO_wdt on Intel and
	// sp5100_tco on AMD. Ubuntu blocks these from loading at boot, so the
	// agent loads it by name when it starts.
	Module string `yaml:"module"`
}

// Watchdog keeps the motherboard's watchdog chip from firing. If the
// kernel freezes, nothing pets the chip and it resets the machine after
// Timeout. A clean stop of labkeeper disarms the chip; a crash does not,
// so systemd restarts labkeeper within seconds and it picks up again.
type Watchdog struct {
	cfg    WatchdogConfig
	on     bool // features.watchdog
	mu     sync.Mutex
	status string
}

func (w *Watchdog) Status() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.status
}

func (w *Watchdog) set(s string) {
	w.mu.Lock()
	w.status = s
	w.mu.Unlock()
}

func cpuVendor() string {
	b, _ := os.ReadFile("/proc/cpuinfo")
	s := string(b)
	switch {
	case strings.Contains(s, "GenuineIntel"):
		return "intel"
	case strings.Contains(s, "AuthenticAMD"):
		return "amd"
	}
	return ""
}

func watchdogModule(cfgModule string) string {
	if cfgModule != "" && cfgModule != "auto" {
		return cfgModule
	}
	switch cpuVendor() {
	case "intel":
		return "iTCO_wdt"
	case "amd":
		return "sp5100_tco"
	}
	return ""
}

func ioctlInt(fd uintptr, req uintptr, v *int32) error {
	_, _, e := syscall.Syscall(syscall.SYS_IOCTL, fd, req, uintptr(unsafe.Pointer(v)))
	if e != 0 {
		return e
	}
	return nil
}

// Run arms the chip and pets it every tenth of its timeout. dryRun leaves it alone.
func (w *Watchdog) Run(ctx context.Context, dryRun bool, st *Store, self string) {
	if !w.on {
		w.set("off (features.watchdog)")
		return
	}
	if dryRun {
		w.set("not armed (dry run)")
		return
	}
	if _, err := os.Stat(w.cfg.Device); err != nil {
		if mod := watchdogModule(w.cfg.Module); mod != "" {
			exec.Command("modprobe", mod).Run()
			time.Sleep(time.Second)
		}
	}
	f, err := os.OpenFile(w.cfg.Device, os.O_WRONLY, 0)
	if err != nil {
		w.set("can't open " + w.cfg.Device + ": " + err.Error())
		st.AddEvent(self, "watchdog", "hardware watchdog not armed: %v", err)
		return
	}
	fd := f.Fd()
	want := int32(w.cfg.Timeout.Seconds())
	got := want
	if err := ioctlInt(fd, wdiocSetTimeout, &got); err != nil {
		// Some chips refuse long timeouts; keep whatever it has.
		ioctlInt(fd, wdiocGetTimeout, &got)
		st.AddEvent(self, "watchdog", "chip refused %ds timeout (%v); using %ds", want, err, got)
	}
	ioctlInt(fd, wdiocGetTimeout, &got)
	w.set(fmt.Sprintf("armed, %ds", got))
	st.AddEvent(self, "watchdog", "hardware watchdog armed: %s resets the machine if not petted for %ds", w.cfg.Device, got)
	every := time.Duration(got) * time.Second / 10
	if every < time.Second {
		every = time.Second
	}
	if every > 30*time.Second {
		every = 30 * time.Second
	}
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			// Magic close: writing 'V' tells the driver this stop is on purpose.
			f.Write([]byte("V"))
			f.Close()
			w.set("disarmed (labkeeper stopped)")
			return
		case <-t.C:
			var dummy int32
			if err := ioctlInt(fd, wdiocKeepalive, &dummy); err != nil {
				f.Write([]byte{0})
			}
		}
	}
}
