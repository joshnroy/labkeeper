package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

// setup changes only the files listed here, so `setup -undo` can put
// everything back.
const (
	sysctlFile  = "/etc/sysctl.d/90-labkeeper.conf"
	wolUnitFile = "/etc/systemd/system/labkeeper-wol.service"
	setupRecord = "/var/lib/labkeeper/setup.json"
)

var sleepTargets = []string{"sleep.target", "suspend.target", "hibernate.target", "hybrid-sleep.target", "suspend-then-hibernate.target"}

const sysctlBody = `# Written by labkeeper setup. Remove with: sudo labkeeper setup -undo
# Reboot 10 seconds after a kernel panic instead of sitting on the panic screen.
kernel.panic = 10
# Treat a hard CPU lockup as a panic, so the line above reboots it.
kernel.hardlockup_panic = 1
# Deliberately NOT set: vm.panic_on_oom. Running out of memory should kill
# the biggest job, not reboot the machine.
`

type setupRec struct {
	At          time.Time `json:"at"`
	NIC         string    `json:"nic"`
	NMConn      string    `json:"nm_connection,omitempty"`
	NMOldWol    string    `json:"nm_old_wol,omitempty"`
	MaskedSleep []string  `json:"masked_sleep"`
}

type step struct {
	what string
	do   func() error
}

func run(name string, args ...string) error {
	out, err := exec.Command(name, args...).CombinedOutput()
	if err != nil {
		return fmt.Errorf("%s %s: %v: %s", name, strings.Join(args, " "), err, strings.TrimSpace(string(out)))
	}
	return nil
}

func output(name string, args ...string) string {
	out, _ := exec.Command(name, args...).Output()
	return strings.TrimSpace(string(out))
}

// nmConnection returns the NetworkManager connection on nic, if NM runs it.
func nmConnection(nic string) string {
	if _, err := exec.LookPath("nmcli"); err != nil {
		return ""
	}
	for _, line := range strings.Split(output("nmcli", "-t", "-f", "NAME,DEVICE", "connection", "show", "--active"), "\n") {
		i := strings.LastIndex(line, ":")
		if i > 0 && line[i+1:] == nic {
			return strings.ReplaceAll(line[:i], `\:`, ":")
		}
	}
	return ""
}

func cmdSetup(args []string) error {
	fs := flag.NewFlagSet("setup", flag.ExitOnError)
	printOnly := fs.Bool("print", false, "only print what would change")
	undo := fs.Bool("undo", false, "put back everything setup changed")
	nicFlag := fs.String("nic", "", "wired network card for Wake-on-LAN (default: the one with the default route)")
	path := configFlag(fs)
	fs.Parse(args)
	if !*printOnly && os.Geteuid() != 0 {
		return fmt.Errorf("run with sudo (or add -print to preview)")
	}
	if *undo {
		return setupUndo(*printOnly)
	}
	feat := defaultConfig().Features
	if cfg, err := loadConfig(*path); err == nil {
		feat = cfg.Features
	} else {
		fmt.Printf("(no usable config at %s, so setting up every part: %v)\n", *path, err)
	}
	nic := *nicFlag
	if nic == "" {
		nic = defaultNIC()
	}
	if nic == "" {
		return fmt.Errorf("no default network card found; pass -nic NAME")
	}
	if strings.HasPrefix(nic, "wl") && feat.Wake {
		return fmt.Errorf("%s looks like Wi-Fi; Wake-on-LAN needs the wired card, pass -nic", nic)
	}
	ethtool, err := exec.LookPath("ethtool")
	if err != nil && !*printOnly {
		return fmt.Errorf("ethtool is not installed: sudo apt install ethtool")
	}
	if ethtool == "" {
		ethtool = "/usr/sbin/ethtool"
	}
	rec := setupRec{At: time.Now().UTC(), NIC: nic}
	conn := nmConnection(nic)

	wolUnit := fmt.Sprintf(`# Written by labkeeper setup. Turns on Wake-on-LAN (magic packet) at every boot.
[Unit]
Description=Turn on Wake-on-LAN for %[1]s (labkeeper)
After=network-pre.target
Wants=network-pre.target

[Service]
Type=oneshot
ExecStart=%[2]s -s %[1]s wol g
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
`, nic, ethtool)

	var steps []step
	if feat.PanicReboot {
		steps = append(steps, step{"write " + sysctlFile + " (reboot 10 s after a kernel panic or hard lockup)", func() error {
			if err := os.WriteFile(sysctlFile, []byte(sysctlBody), 0o644); err != nil {
				return err
			}
			return run("sysctl", "-q", "-p", sysctlFile)
		}})
	}
	wolSteps := []step{
		{"turn on Wake-on-LAN for " + nic + " now (ethtool -s " + nic + " wol g)", func() error {
			return run(ethtool, "-s", nic, "wol", "g")
		}},
		{"write and enable " + wolUnitFile + " (turns Wake-on-LAN on at every boot)", func() error {
			if err := os.WriteFile(wolUnitFile, []byte(wolUnit), 0o644); err != nil {
				return err
			}
			if err := run("systemctl", "daemon-reload"); err != nil {
				return err
			}
			return run("systemctl", "enable", "labkeeper-wol.service")
		}},
	}
	if feat.Wake {
		steps = append(steps, wolSteps...)
	}
	if conn != "" && feat.Wake {
		steps = append(steps, step{"set Wake-on-LAN to magic packet on NetworkManager connection \"" + conn + "\" (so NetworkManager doesn't turn it off)", func() error {
			rec.NMConn = conn
			rec.NMOldWol = output("nmcli", "-g", "802-3-ethernet.wake-on-lan", "connection", "show", conn)
			return run("nmcli", "connection", "modify", conn, "802-3-ethernet.wake-on-lan", "magic")
		}})
	}
	var toMask []string
	for _, t := range sleepTargets {
		if output("systemctl", "is-enabled", t) != "masked" {
			toMask = append(toMask, t)
		}
	}
	if len(toMask) > 0 && feat.NoSleep {
		steps = append(steps, step{"stop the machine from ever sleeping (systemctl mask " + strings.Join(toMask, " ") + ")", func() error {
			rec.MaskedSleep = toMask
			return run("systemctl", append([]string{"mask"}, toMask...)...)
		}})
	}
	if mod := watchdogModule("auto"); mod != "" && feat.Watchdog {
		steps = append(steps, step{"check that the watchdog driver " + mod + " exists (labkeeper loads it when it starts)", func() error {
			return run("modinfo", "-n", mod)
		}})
	}

	if len(steps) == 0 {
		fmt.Println("Nothing to set up: the parts that need it are off under features: in the config.")
		return nil
	}
	if *printOnly {
		fmt.Println("labkeeper setup would:")
		for i, s := range steps {
			fmt.Printf("  %d. %s\n", i+1, s.what)
		}
		fmt.Println("Nothing changed. Undo later with: sudo labkeeper setup -undo")
		return nil
	}
	var failed int
	for i, s := range steps {
		err := s.do()
		mark := "ok"
		if err != nil {
			mark = "FAILED: " + err.Error()
			failed++
		}
		fmt.Printf("%d. %s ... %s\n", i+1, s.what, mark)
	}
	os.MkdirAll(filepath.Dir(setupRecord), 0o755)
	b, _ := json.MarshalIndent(rec, "", "  ")
	os.WriteFile(setupRecord, b, 0o644)
	fmt.Println("\nNext: set the BIOS (see the install guide), then run: labkeeper check")
	if failed > 0 {
		return fmt.Errorf("%d step(s) failed", failed)
	}
	return nil
}

func setupUndo(printOnly bool) error {
	var rec setupRec
	if b, err := os.ReadFile(setupRecord); err == nil {
		json.Unmarshal(b, &rec)
	}
	steps := []step{
		{"remove " + sysctlFile + " (takes full effect at next boot)", func() error {
			err := os.Remove(sysctlFile)
			if os.IsNotExist(err) {
				return nil
			}
			return err
		}},
		{"disable and remove labkeeper-wol.service", func() error {
			exec.Command("systemctl", "disable", "labkeeper-wol.service").Run()
			os.Remove(wolUnitFile)
			return run("systemctl", "daemon-reload")
		}},
	}
	if rec.NMConn != "" {
		old := rec.NMOldWol
		if old == "" {
			old = "default"
		}
		steps = append(steps, step{"set NetworkManager connection \"" + rec.NMConn + "\" Wake-on-LAN back to " + old, func() error {
			return run("nmcli", "connection", "modify", rec.NMConn, "802-3-ethernet.wake-on-lan", old)
		}})
	}
	if len(rec.MaskedSleep) > 0 {
		steps = append(steps, step{"allow sleep again (systemctl unmask " + strings.Join(rec.MaskedSleep, " ") + ")", func() error {
			return run("systemctl", append([]string{"unmask"}, rec.MaskedSleep...)...)
		}})
	}
	if printOnly {
		fmt.Println("labkeeper setup -undo would:")
		for i, s := range steps {
			fmt.Printf("  %d. %s\n", i+1, s.what)
		}
		return nil
	}
	for i, s := range steps {
		err := s.do()
		mark := "ok"
		if err != nil {
			mark = "FAILED: " + err.Error()
		}
		fmt.Printf("%d. %s ... %s\n", i+1, s.what, mark)
	}
	os.Remove(setupRecord)
	fmt.Println("Wake-on-LAN stays on until the next boot; the BIOS settings are yours to change back.")
	return nil
}

func readTrim(path string) string {
	b, _ := os.ReadFile(path)
	return strings.TrimSpace(string(b))
}

// cmdCheck reports whether this machine is ready, without changing anything.
func cmdCheck(args []string) error {
	fs := flag.NewFlagSet("check", flag.ExitOnError)
	path := configFlag(fs)
	fs.Parse(args)
	ok := func(good bool, label, detail string) {
		mark := "ok  "
		if !good {
			mark = "FIX "
		}
		fmt.Printf("  %s %-22s %s\n", mark, label, detail)
	}
	info := func(label, detail string) { fmt.Printf("  --   %-22s %s\n", label, detail) }
	feat := defaultConfig().Features
	cfgForFeat, cfgErr := loadConfig(*path)
	if cfgErr == nil {
		feat = cfgForFeat.Features
	}
	// off prints a feature that's turned off instead of judging it.
	off := func(label, key string) { fmt.Printf("  off  %-22s turned off (features.%s)\n", label, key) }

	fmt.Println("This machine:")
	info("board", strings.TrimSpace(readTrim("/sys/class/dmi/id/board_vendor")+" "+readTrim("/sys/class/dmi/id/board_name")))
	mod := watchdogModule("auto")
	info("cpu", cpuVendor()+" (watchdog driver "+mod+")")
	devs, _ := filepath.Glob("/dev/watchdog*")
	if !feat.Watchdog {
		off("watchdog chip", "watchdog")
	} else if len(devs) == 0 {
		ok(false, "watchdog chip", "no /dev/watchdog yet. Test: sudo modprobe "+mod+" && ls /dev/watchdog*")
	} else {
		ok(true, "watchdog chip", watchdogSummary())
	}
	nic := defaultNIC()
	wol := wakeOnLANSetting(nic)
	switch {
	case !feat.Wake:
		off("wake-on-lan", "wake")
	case nic == "":
		ok(false, "wake-on-lan", "no default network card")
	case wol == "":
		ok(false, "wake-on-lan", nic+": couldn't read (install ethtool, run with sudo)")
	case strings.Contains(wol, "g"):
		ok(true, "wake-on-lan", nic+": on (magic packet)")
	default:
		ok(false, "wake-on-lan", nic+": off ("+wol+"); run sudo labkeeper setup")
	}
	if ifc, err := net.InterfaceByName(nic); err == nil {
		info("mac", ifc.HardwareAddr.String()+" (use this in the config)")
		addrs, _ := ifc.Addrs()
		for _, a := range addrs {
			if ipn, ok2 := a.(*net.IPNet); ok2 && ipn.IP.To4() != nil {
				bc := make(net.IP, 4)
				ip4, m := ipn.IP.To4(), ipn.Mask
				for i := 0; i < 4; i++ {
					bc[i] = ip4[i] | ^m[i]
				}
				info("address", ipn.String()+", broadcast "+bc.String())
			}
		}
	}
	if ifc, gw := defaultRoute(); ifc == "" {
		ok(false, "network", "no default route: this machine has no network right now")
	} else {
		kind := "wired"
		if isWiFi(ifc) {
			kind = "Wi-Fi"
		}
		dc := defaultConfig()
		p := newNetWatcher(&dc, "", nil, nil, func() int { return 0 }).probe()
		ok(p.OK, "network", ifc+" ("+kind+"), default route via "+gw+": "+p.Detail)
		if kind == "Wi-Fi" && feat.Wake {
			ok(false, "wired for wakes", ifc+" is Wi-Fi. Wake-on-LAN almost never works over Wi-Fi; plug in a cable and use the wired card's mac in the config")
		}
	}
	var unmasked []string
	for _, t := range sleepTargets {
		if s := output("systemctl", "is-enabled", t); s != "masked" && s != "" {
			unmasked = append(unmasked, t)
		}
	}
	if feat.NoSleep {
		ok(len(unmasked) == 0, "sleep off", map[bool]string{true: "sleep targets masked", false: "can still sleep: " + strings.Join(unmasked, ", ")}[len(unmasked) == 0])
	} else {
		off("sleep off", "no_sleep")
	}
	panicSec := readTrim("/proc/sys/kernel/panic")
	if feat.PanicReboot {
		ok(panicSec != "0" && panicSec != "", "reboot on panic", "kernel.panic = "+panicSec)
	} else {
		off("reboot on panic", "panic_reboot")
	}
	oomd := output("systemctl", "is-active", "systemd-oomd")
	ok(oomd == "active", "systemd-oomd", oomd+" (stops memory thrashing before it freezes the machine)")
	info("BIOS", "can't be checked from here: AC power recovery = Power On, Wake on LAN on, ErP/deep sleep off")

	cfg, err := cfgForFeat, cfgErr
	if err != nil {
		fmt.Println("\nConfig:", err)
		return nil
	}
	fmt.Println("\nConfig " + *path + ":")
	self, err := cfg.detectSelf()
	if err != nil {
		ok(false, "this machine", err.Error())
		return nil
	}
	ok(true, "this machine", self+map[bool]string{true: " (dry run: watching only)", false: " (live)"}[cfg.DryRun])
	me := cfg.machine(self)
	var mates []string
	for _, m := range cfg.Machines {
		if m.Name != self && m.Broadcast == me.Broadcast {
			mates = append(mates, m.Name)
		}
	}
	fmt.Println("  --   features               " + featureSummary(cfg.Features))
	if !cfg.Features.Wake {
		off("who can wake it", "wake")
	} else {
		ok(len(mates) > 0, "who can wake it", map[bool]string{true: strings.Join(mates, ", "), false: "nobody: no other machine shares broadcast " + me.Broadcast}[len(mates) > 0])
	}
	if cfg.Features.PowerCycle {
		if cfg.PlugCount() == 0 {
			ok(false, "smart plugs", "power_cycle is on but no machine has a plug: in the config")
		}
		d := wizDriver{timeout: cfg.Power.Timeout.Duration}
		for i := range cfg.Machines {
			m := &cfg.Machines[i]
			if m.Plug == nil {
				continue
			}
			on, err := d.State(m.Plug)
			if err != nil {
				ok(false, "plug "+m.Name, err.Error())
			} else {
				ok(on, "plug "+m.Name, map[bool]string{true: "on at " + m.Plug.Address, false: "reads OFF at " + m.Plug.Address}[on])
			}
		}
		info("BIOS for plugs", "each plugged machine needs Restore on AC Power Loss = Power On")
	}
	if _, err := readSecret(cfg.SecretFile); err != nil {
		ok(false, "shared secret", err.Error())
	} else {
		ok(true, "shared secret", cfg.SecretFile)
	}
	return nil
}
