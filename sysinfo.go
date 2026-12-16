package main

import (
	"bufio"
	"context"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

type GPU struct {
	Name      string  `json:"name"`
	UtilPct   float64 `json:"util_pct"`
	MemUsedMB float64 `json:"mem_used_mb"`
	MemTotMB  float64 `json:"mem_total_mb"`
	TempC     float64 `json:"temp_c"`
}

// SelfInfo is what an agent reports about its own machine.
type SelfInfo struct {
	Name        string       `json:"name"`
	Hostname    string       `json:"hostname"`
	Version     string       `json:"version"`
	DryRun      bool         `json:"dry_run"`
	Time        time.Time    `json:"time"`
	UptimeSec   float64      `json:"uptime_sec"`
	Load1       float64      `json:"load1"`
	CPUs        int          `json:"cpus"`
	MemTotalMB  float64      `json:"mem_total_mb"`
	MemAvailMB  float64      `json:"mem_avail_mb"`
	DiskFreeGB  float64      `json:"disk_free_gb"`
	DiskTotalGB float64      `json:"disk_total_gb"`
	GPUs        []GPU        `json:"gpus"`
	WakeOnLAN   string       `json:"wake_on_lan"` // e.g. "g" (on), "d" (off), "" unknown
	NIC         string       `json:"nic"`
	Watchdog    string       `json:"watchdog"` // what we know about the hardware watchdog
	Health      HealthStatus `json:"health"`
	Network     NetStatus    `json:"network"`
	Pauses      []Pause      `json:"pauses"`
	// This machine's own IPv4 addresses, so people can see when the
	// router has handed it a new one.
	Addresses []string `json:"addresses"`
}

func readFloatFields(path string) []float64 {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var out []float64
	for _, f := range strings.Fields(string(b)) {
		v, err := strconv.ParseFloat(f, 64)
		if err != nil {
			break
		}
		out = append(out, v)
	}
	return out
}

func uptimeSec() float64 {
	f := readFloatFields("/proc/uptime")
	if len(f) == 0 {
		return 0
	}
	return f[0]
}

func meminfo() (totalMB, availMB float64) {
	f, err := os.Open("/proc/meminfo")
	if err != nil {
		return
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		parts := strings.Fields(sc.Text())
		if len(parts) < 2 {
			continue
		}
		v, _ := strconv.ParseFloat(parts[1], 64)
		switch parts[0] {
		case "MemTotal:":
			totalMB = v / 1024
		case "MemAvailable:":
			availMB = v / 1024
		}
	}
	return
}

func diskFree(path string) (freeGB, totalGB float64) {
	var st syscall.Statfs_t
	if syscall.Statfs(path, &st) != nil {
		return
	}
	bs := float64(st.Bsize)
	return float64(st.Bavail) * bs / 1e9, float64(st.Blocks) * bs / 1e9
}

func runQuiet(timeout time.Duration, name string, args ...string) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	out, err := exec.CommandContext(ctx, name, args...).Output()
	return string(out), err
}

// defaultNIC is the network card that carries the default route.
func defaultNIC() string {
	f, err := os.Open("/proc/net/route")
	if err != nil {
		return ""
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		p := strings.Fields(sc.Text())
		if len(p) > 2 && p[1] == "00000000" && p[0] != "Iface" {
			return p[0]
		}
	}
	return ""
}

func wakeOnLANSetting(nic string) string {
	if nic == "" {
		return ""
	}
	out, err := runQuiet(3*time.Second, "ethtool", nic)
	if err != nil {
		return ""
	}
	for _, line := range strings.Split(out, "\n") {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "Wake-on:") {
			return strings.TrimSpace(strings.TrimPrefix(line, "Wake-on:"))
		}
	}
	return ""
}

func watchdogSummary() string {
	devs, _ := filepath.Glob("/dev/watchdog*")
	if len(devs) == 0 {
		return "no watchdog device"
	}
	ident, _ := os.ReadFile("/sys/class/watchdog/watchdog0/identity")
	timeout, _ := os.ReadFile("/sys/class/watchdog/watchdog0/timeout")
	state, _ := os.ReadFile("/sys/class/watchdog/watchdog0/state")
	s := strings.TrimSpace(string(ident))
	if s == "" {
		s = "watchdog"
	}
	if t := strings.TrimSpace(string(timeout)); t != "" {
		s += ", timeout " + t + "s"
	}
	if st := strings.TrimSpace(string(state)); st != "" {
		s += ", " + st
	}
	return s
}

func nvidiaGPUs() []GPU {
	out, err := runQuiet(5*time.Second, "nvidia-smi",
		"--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
		"--format=csv,noheader,nounits")
	if err != nil {
		return nil
	}
	var gpus []GPU
	for _, line := range strings.Split(strings.TrimSpace(out), "\n") {
		p := strings.Split(line, ",")
		if len(p) < 5 {
			continue
		}
		num := func(s string) float64 { v, _ := strconv.ParseFloat(strings.TrimSpace(s), 64); return v }
		gpus = append(gpus, GPU{Name: strings.TrimSpace(p[0]), UtilPct: num(p[1]), MemUsedMB: num(p[2]), MemTotMB: num(p[3]), TempC: num(p[4])})
	}
	return gpus
}

// slowInfo caches the parts that run other programs.
type slowInfo struct {
	mu   sync.Mutex
	at   time.Time
	gpus []GPU
	wol  string
	nic  string
	wdog string
}

func (s *slowInfo) get() ([]GPU, string, string, string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if time.Since(s.at) > 30*time.Second {
		s.nic = defaultNIC()
		s.gpus = nvidiaGPUs()
		s.wol = wakeOnLANSetting(s.nic)
		s.wdog = watchdogSummary()
		s.at = time.Now()
	}
	return s.gpus, s.wol, s.nic, s.wdog
}

func procCount() int {
	b, err := os.ReadFile("/proc/cpuinfo")
	if err != nil {
		return 0
	}
	return strings.Count(string(b), "\nprocessor") + boolInt(strings.HasPrefix(string(b), "processor"))
}

func boolInt(b bool) int {
	if b {
		return 1
	}
	return 0
}

// lanAddresses lists IPv4 addresses on real network cards (and Tailscale),
// skipping loopback and container bridges.
func lanAddresses() []string {
	ifs, err := net.Interfaces()
	if err != nil {
		return nil
	}
	var out []string
	for _, i := range ifs {
		if i.Flags&net.FlagLoopback != 0 || i.Flags&net.FlagUp == 0 {
			continue
		}
		n := i.Name
		if strings.HasPrefix(n, "docker") || strings.HasPrefix(n, "br-") || strings.HasPrefix(n, "veth") || strings.HasPrefix(n, "virbr") {
			continue
		}
		addrs, _ := i.Addrs()
		for _, a := range addrs {
			if ipn, ok := a.(*net.IPNet); ok && ipn.IP.To4() != nil {
				out = append(out, n+" "+ipn.String())
			}
		}
	}
	return out
}
