package main

import (
	"bytes"
	"fmt"
	"io"
	"net"
	"os"
	"sort"
	"strings"
	"time"

	"gopkg.in/yaml.v3"
)

// Duration lets the config file use values like "60s" or "10m".
type Duration struct{ time.Duration }

func (d *Duration) UnmarshalYAML(n *yaml.Node) error {
	v, err := time.ParseDuration(n.Value)
	if err != nil {
		return fmt.Errorf("bad duration %q: %w", n.Value, err)
	}
	d.Duration = v
	return nil
}

func (d Duration) MarshalYAML() (interface{}, error) { return d.String(), nil }

type Machine struct {
	Name string `yaml:"name" json:"name"`
	// MAC of the wired card that Wake-on-LAN is set up on.
	MAC string `yaml:"mac" json:"mac"`
	// Where this machine's agent answers: an IP or host name, optionally with :port.
	Address string `yaml:"address" json:"address"`
	// Broadcast address of the machine's subnet, e.g. 192.168.0.255.
	// Only machines that share it can wake this machine, because
	// routers drop Wake-on-LAN broadcasts.
	Broadcast string `yaml:"broadcast" json:"broadcast"`
	// Optional note shown on the status page (room, owner, ...).
	Note string `yaml:"note" json:"note,omitempty"`
	// Optional smart plug this machine is powered through. Used only when
	// features.power_cycle is on.
	Plug *Plug `yaml:"plug" json:"plug,omitempty"`
}

// Features turns each part of labkeeper on or off. Every part works on
// its own; turning one off leaves the others as they are.
type Features struct {
	// Wake machines that are off or asleep with Wake-on-LAN, and the Wake button.
	Wake bool `yaml:"wake" json:"wake"`
	// Keep the motherboard watchdog chip armed (resets a frozen kernel).
	Watchdog bool `yaml:"watchdog" json:"watchdog"`
	// Reboot this machine when SSH, starting programs or the disk keep failing.
	HealthReboot bool `yaml:"health_reboot" json:"health_reboot"`
	// Restart networking, then reboot, when this machine loses its network.
	NetworkRecovery bool `yaml:"network_recovery" json:"network_recovery"`
	// Power-cycle a stuck machine through its smart plug, and the Power cycle button.
	PowerCycle bool `yaml:"power_cycle" json:"power_cycle"`
	// Serve the status page on the listen address. The API that machines
	// use to talk to each other stays on either way.
	StatusPage bool `yaml:"status_page" json:"status_page"`
	// Allow Pause, Resume, Wake and Power cycle from the status page with
	// the lab password. The labkeeper command works either way.
	Buttons bool `yaml:"buttons" json:"buttons"`
	// Post alerts to Slack (also needs alerts.slack_webhook_file).
	SlackAlerts bool `yaml:"slack_alerts" json:"slack_alerts"`
	// labkeeper setup: reboot 10 s after a kernel panic or hard lockup.
	PanicReboot bool `yaml:"panic_reboot" json:"panic_reboot"`
	// labkeeper setup: stop the machine from ever sleeping.
	NoSleep bool `yaml:"no_sleep" json:"no_sleep"`
}

type PeerConfig struct {
	CheckEvery         Duration   `yaml:"check_every"`
	DownAfter          Duration   `yaml:"down_after"`
	WakeBackoff        []Duration `yaml:"wake_backoff"`
	WakeMaxInterval    Duration   `yaml:"wake_max_interval"`
	EscalateAfterWakes int        `yaml:"escalate_after_wakes"`
	ProbeTimeout       Duration   `yaml:"probe_timeout"`
	WolPort            int        `yaml:"wol_port"`
}

type HealthConfig struct {
	CheckEvery  Duration `yaml:"check_every"`
	RebootAfter Duration `yaml:"reboot_after"`
	BootGrace   Duration `yaml:"boot_grace"`
	// Which checks count. Any of: sshd, fork, disk.
	Checks []string `yaml:"checks"`
	// Address of the local SSH server for the sshd check.
	SSHAddress string `yaml:"ssh_address"`
	// Never health-reboot more often than this.
	MinRebootGap Duration `yaml:"min_reboot_gap"`
	// Stop health reboots after this many in 24 hours (avoid a reboot loop).
	MaxRebootsPerDay int `yaml:"max_reboots_per_day"`
}

type AlertConfig struct {
	// File holding a Slack incoming-webhook URL. Empty means no Slack alerts.
	SlackWebhookFile string `yaml:"slack_webhook_file"`
}

type Config struct {
	Lab    string `yaml:"lab"`
	Listen string `yaml:"listen"`
	// If set, overrides which machine in the list this one is.
	// Otherwise the agent matches its own network cards' MACs.
	Self string `yaml:"self"`
	// In dry run the agent watches and logs what it would do, but sends
	// no automatic wakes and never reboots. A wake you press by hand still goes.
	DryRun bool `yaml:"dry_run"`
	// Shared secret, the same file on every machine (0600, root only).
	SecretFile string `yaml:"secret_file"`
	// Password for Pause/Resume/Wake on the status page.
	UIPasswordFile string `yaml:"ui_password_file"`
	StateDir       string `yaml:"state_dir"`

	Machines []Machine      `yaml:"machines"`
	Features Features       `yaml:"features"`
	Peer     PeerConfig     `yaml:"peer"`
	Health   HealthConfig   `yaml:"health"`
	Network  NetworkConfig  `yaml:"network"`
	Watchdog WatchdogConfig `yaml:"watchdog"`
	Power    PowerConfig    `yaml:"power"`
	Alerts   AlertConfig    `yaml:"alerts"`
}

func defaultConfig() Config {
	return Config{
		Lab:            "lab",
		Listen:         ":7171",
		DryRun:         true,
		SecretFile:     "/etc/labkeeper/secret",
		UIPasswordFile: "/etc/labkeeper/ui-password",
		StateDir:       "/var/lib/labkeeper",
		Features: Features{Wake: true, Watchdog: true, HealthReboot: true, NetworkRecovery: true,
			PowerCycle: false, StatusPage: true, Buttons: true, SlackAlerts: true, PanicReboot: true, NoSleep: true},
		Peer: PeerConfig{
			CheckEvery:         Duration{60 * time.Second},
			DownAfter:          Duration{3 * time.Minute},
			WakeBackoff:        []Duration{{5 * time.Minute}, {10 * time.Minute}, {20 * time.Minute}, {40 * time.Minute}},
			WakeMaxInterval:    Duration{time.Hour},
			EscalateAfterWakes: 2,
			ProbeTimeout:       Duration{4 * time.Second},
			WolPort:            9,
		},
		Health: HealthConfig{
			CheckEvery:       Duration{30 * time.Second},
			RebootAfter:      Duration{10 * time.Minute},
			BootGrace:        Duration{15 * time.Minute},
			Checks:           []string{"sshd", "fork", "disk"},
			SSHAddress:       "127.0.0.1:22",
			MinRebootGap:     Duration{time.Hour},
			MaxRebootsPerDay: 3,
		},
		Network: NetworkConfig{
			CheckEvery:     Duration{30 * time.Second},
			Targets:        []string{"1.1.1.1:443", "8.8.8.8:53"},
			RestartAfter:   Duration{5 * time.Minute},
			RebootAfter:    Duration{20 * time.Minute},
			RestartCommand: "auto",
		},
		Watchdog: WatchdogConfig{Device: "/dev/watchdog0", Timeout: Duration{5 * time.Minute}, Module: "auto"},
		Power: PowerConfig{
			NotRespondingAfter: Duration{20 * time.Minute},
			AfterWakes:         3,
			DownAfter:          Duration{30 * time.Minute},
			OffFor:             Duration{15 * time.Second},
			MinGap:             Duration{time.Hour},
			MaxPerDay:          3,
			Timeout:            Duration{3 * time.Second},
		},
	}
}

func loadConfig(path string) (*Config, error) {
	c := defaultConfig()
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if err := decodeStrict(b, &c); err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	if err := c.validate(); err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	return &c, nil
}

// decodeStrict rejects keys labkeeper doesn't know, so a typo or an old
// setting doesn't get ignored without a word.
func decodeStrict(b []byte, c *Config) error {
	d := yaml.NewDecoder(bytes.NewReader(b))
	d.KnownFields(true)
	err := d.Decode(c)
	if err == io.EOF {
		return nil
	}
	if err != nil && strings.Contains(err.Error(), "field enabled not found") {
		return fmt.Errorf("%w (since 0.2, turn parts on and off under features: instead of enabled:)", err)
	}
	return err
}

func (c *Config) validate() error {
	if len(c.Machines) == 0 {
		return fmt.Errorf("no machines listed")
	}
	seen := map[string]bool{}
	for i := range c.Machines {
		m := &c.Machines[i]
		if m.Name == "" {
			return fmt.Errorf("machine %d has no name", i+1)
		}
		if seen[m.Name] {
			return fmt.Errorf("machine %q is listed twice", m.Name)
		}
		seen[m.Name] = true
		hw, err := net.ParseMAC(m.MAC)
		if err != nil || len(hw) != 6 {
			return fmt.Errorf("machine %q: bad mac %q", m.Name, m.MAC)
		}
		m.MAC = hw.String()
		if m.Address == "" {
			return fmt.Errorf("machine %q: no address", m.Name)
		}
		if net.ParseIP(m.Broadcast) == nil {
			return fmt.Errorf("machine %q: bad broadcast %q", m.Name, m.Broadcast)
		}
		if m.Plug != nil {
			if m.Plug.Type == "" {
				m.Plug.Type = "wiz"
			}
			if m.Plug.Type != "wiz" {
				return fmt.Errorf("machine %q: plug type %q isn't supported (only wiz)", m.Name, m.Plug.Type)
			}
			if net.ParseIP(hostOnly(m.Plug.Address)) == nil {
				return fmt.Errorf("machine %q: plug address %q should be an IP address (give the plug a fixed address in the router)", m.Name, m.Plug.Address)
			}
		}
	}
	sort.Slice(c.Machines, func(i, j int) bool { return c.Machines[i].Name < c.Machines[j].Name })
	if len(c.Peer.WakeBackoff) == 0 {
		return fmt.Errorf("peer.wake_backoff is empty")
	}
	for _, ch := range c.Health.Checks {
		switch ch {
		case "sshd", "fork", "disk":
		default:
			return fmt.Errorf("unknown health check %q", ch)
		}
	}
	if c.Features.NetworkRecovery && c.Network.CheckEvery.Duration <= 0 {
		return fmt.Errorf("network.check_every must be above 0")
	}
	if r, b := c.Network.RestartAfter.Duration, c.Network.RebootAfter.Duration; r > 0 && b > 0 && b <= 2*r {
		return fmt.Errorf("network.reboot_after (%s) should be more than twice network.restart_after (%s), so both restarts get a chance", b, r)
	}
	if c.Features.PowerCycle {
		if c.Power.OffFor.Duration < 5*time.Second {
			return fmt.Errorf("power.off_for should be at least 5s so the power supply fully resets")
		}
		if c.Power.MaxPerDay < 1 {
			return fmt.Errorf("power.max_per_day must be at least 1")
		}
	}
	return nil
}

// PlugCount is how many machines have a smart plug listed.
func (c *Config) PlugCount() int {
	n := 0
	for _, m := range c.Machines {
		if m.Plug != nil {
			n++
		}
	}
	return n
}

func (c *Config) machine(name string) *Machine {
	for i := range c.Machines {
		if c.Machines[i].Name == name {
			return &c.Machines[i]
		}
	}
	return nil
}

// agentURL returns the base URL of a machine's agent.
func (c *Config) agentURL(m *Machine) string {
	addr := m.Address
	if _, _, err := net.SplitHostPort(addr); err != nil {
		_, port, _ := net.SplitHostPort(c.Listen)
		if port == "" {
			port = "7171"
		}
		addr = net.JoinHostPort(addr, port)
	}
	return "http://" + addr
}

// detectSelf finds which configured machine this host is, by MAC.
func (c *Config) detectSelf() (string, error) {
	if c.Self != "" {
		if c.machine(c.Self) == nil {
			return "", fmt.Errorf("self %q is not in the machine list", c.Self)
		}
		return c.Self, nil
	}
	ifs, err := net.Interfaces()
	if err != nil {
		return "", err
	}
	var macs []string
	for _, i := range ifs {
		if len(i.HardwareAddr) == 6 {
			macs = append(macs, i.HardwareAddr.String())
		}
	}
	for _, m := range c.Machines {
		for _, mac := range macs {
			if strings.EqualFold(m.MAC, mac) {
				return m.Name, nil
			}
		}
	}
	return "", fmt.Errorf("none of this host's MACs (%s) is in the machine list; set self: in the config", strings.Join(macs, ", "))
}

// featureSummary lists which parts are on, for logs and labkeeper check.
func featureSummary(f Features) string {
	parts := []struct {
		name string
		on   bool
	}{{"wake", f.Wake}, {"watchdog", f.Watchdog}, {"health_reboot", f.HealthReboot},
		{"network_recovery", f.NetworkRecovery}, {"power_cycle", f.PowerCycle}, {"status_page", f.StatusPage},
		{"buttons", f.Buttons}, {"slack_alerts", f.SlackAlerts}, {"panic_reboot", f.PanicReboot}, {"no_sleep", f.NoSleep}}
	var on, offs []string
	for _, p := range parts {
		if p.on {
			on = append(on, p.name)
		} else {
			offs = append(offs, p.name)
		}
	}
	s := "on: " + strings.Join(on, ", ")
	if len(offs) > 0 {
		s += "; off: " + strings.Join(offs, ", ")
	}
	return s
}
