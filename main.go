package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"text/tabwriter"
	"time"
)

var version = "0.2.0-prototype"

func osHostname() (string, error) { return os.Hostname() }

const usage = `labkeeper keeps lab machines on: it wakes machines that are off or
asleep, and reboots its own machine when it hangs.

Usage:
  labkeeper run      [-config FILE]           run the agent (systemd does this)
  labkeeper status   [-config FILE]           show every machine as this one sees it
  labkeeper pause    MACHINE -for 8h [-reason TEXT]   stop wakes and reboots for a while
  labkeeper resume   MACHINE                  end a pause early
  labkeeper wake     MACHINE                  send a wake now
  labkeeper power-cycle MACHINE               turn its smart plug off and on again
  labkeeper check    [-config FILE]           check this machine's watchdog, Wake-on-LAN, sleep
  labkeeper setup    [-print] [-undo] [-nic NAME]   prepare this machine (needs sudo)
  labkeeper secret                            print a new random shared secret
  labkeeper version

Config defaults to /etc/labkeeper/config.yaml.
`

func main() {
	log.SetFlags(0)
	if len(os.Args) < 2 {
		fmt.Print(usage)
		os.Exit(2)
	}
	cmd, args := os.Args[1], os.Args[2:]
	var err error
	switch cmd {
	case "run":
		err = cmdRun(args)
	case "status":
		err = cmdStatus(args)
	case "pause", "resume", "wake", "power-cycle":
		err = cmdAction(cmd, args)
	case "check":
		err = cmdCheck(args)
	case "setup":
		err = cmdSetup(args)
	case "secret":
		b := make([]byte, 32)
		rand.Read(b)
		fmt.Println(hex.EncodeToString(b))
	case "version", "-v", "--version":
		fmt.Println("labkeeper", version)
	case "help", "-h", "--help":
		fmt.Print(usage)
	default:
		fmt.Fprintf(os.Stderr, "unknown command %q\n\n%s", cmd, usage)
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "labkeeper:", err)
		os.Exit(1)
	}
}

func configFlag(fs *flag.FlagSet) *string {
	return fs.String("config", "/etc/labkeeper/config.yaml", "config file")
}

func cmdRun(args []string) error {
	fs := flag.NewFlagSet("run", flag.ExitOnError)
	path := configFlag(fs)
	fs.Parse(args)
	log.SetFlags(log.LstdFlags)
	cfg, err := loadConfig(*path)
	if err != nil {
		return err
	}
	self, err := cfg.detectSelf()
	if err != nil {
		return err
	}
	secret, err := readSecret(cfg.SecretFile)
	if err != nil {
		return fmt.Errorf("reading shared secret: %w (make one with: labkeeper secret)", err)
	}
	if len(secret) < 16 {
		return fmt.Errorf("shared secret in %s is too short", cfg.SecretFile)
	}
	pw, err := readSecret(cfg.UIPasswordFile)
	if err != nil {
		log.Printf("no lab password file (%v): buttons on the status page are off", err)
	}
	st, err := openStore(cfg.StateDir)
	if err != nil {
		return err
	}
	h := newHealthWatcher(cfg, self, st)
	mon := newMonitor(cfg, self, st, h, secret)
	nw := newNetWatcher(cfg, self, st, h, mon.ReachablePeers)
	mon.net = nw
	wd := &Watchdog{cfg: cfg.Watchdog, on: cfg.Features.Watchdog}
	mon.wdog = wd
	if cfg.Features.SlackAlerts {
		mon.alert = slackAlerter(cfg.Alerts.SlackWebhookFile, cfg.Lab)
	}
	if cfg.Features.PowerCycle && cfg.PlugCount() == 0 {
		log.Printf("features.power_cycle is on, but no machine has a plug: in the config")
	}
	srv := &Server{cfg: cfg, mon: mon, store: st, secret: secret, password: pw,
		client: &http.Client{Timeout: cfg.Peer.ProbeTimeout.Duration}}

	mode := "live"
	if cfg.DryRun {
		mode = "dry run (watching only)"
	}
	st.AddEvent(self, "start", "labkeeper %s started, %s, %d machines; %s", version, mode, len(cfg.Machines), featureSummary(cfg.Features))

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	go wd.Run(ctx, cfg.DryRun, st, self)
	go h.Run(ctx)
	go nw.Run(ctx)
	go mon.Run(ctx)

	ln, err := net.Listen("tcp", cfg.Listen)
	if err != nil {
		return err
	}
	hs := &http.Server{Handler: srv.routes(), ReadHeaderTimeout: 5 * time.Second}
	go func() {
		<-ctx.Done()
		sctx, c := context.WithTimeout(context.Background(), 3*time.Second)
		defer c()
		hs.Shutdown(sctx)
	}()
	log.Printf("status page on http://%s/", ln.Addr())
	if err := hs.Serve(ln); err != http.ErrServerClosed {
		return err
	}
	return nil
}

func localURL(cfg *Config) string {
	_, port, _ := net.SplitHostPort(cfg.Listen)
	if port == "" {
		port = "7171"
	}
	return "http://127.0.0.1:" + port
}

func cmdStatus(args []string) error {
	fs := flag.NewFlagSet("status", flag.ExitOnError)
	path := configFlag(fs)
	asJSON := fs.Bool("json", false, "print JSON")
	fs.Parse(args)
	cfg, err := loadConfig(*path)
	if err != nil {
		return err
	}
	resp, err := http.Get(localURL(cfg) + "/api/cluster")
	if err != nil {
		return fmt.Errorf("agent not running here? %w", err)
	}
	defer resp.Body.Close()
	var cr ClusterResponse
	if err := json.NewDecoder(resp.Body).Decode(&cr); err != nil {
		return err
	}
	if *asJSON {
		b, _ := json.MarshalIndent(cr, "", "  ")
		fmt.Println(string(b))
		return nil
	}
	if cr.DryRun {
		fmt.Println("Dry run: watching only, no automatic wakes or reboots.")
	}
	tw := tabwriter.NewWriter(os.Stdout, 0, 2, 2, ' ', 0)
	fmt.Fprintln(tw, "MACHINE\tSTATE\tSSH\tUPTIME\tWAKE-ON-LAN\tWATCHDOG\tNOTE")
	for _, m := range cr.Machines {
		up, wol, wd := "-", "-", "-"
		if m.Info != nil {
			up = (time.Duration(m.Info.UptimeSec) * time.Second).Round(time.Minute).String()
			wol = map[string]string{"g": "on", "d": "OFF", "": "?"}[m.Info.WakeOnLAN]
			if wol == "" {
				wol = m.Info.WakeOnLAN
			}
			wd = m.Info.Watchdog
		}
		note := m.Detail
		if m.Paused != nil {
			note = describePause(*m.Paused, time.Now())
		}
		if m.State == StateDown && m.NextWake != nil {
			note = fmt.Sprintf("%d wakes sent; next %s by %s", m.Wakes, m.NextWake.Local().Format("15:04"), m.Sender)
		}
		ssh := m.SSH
		if ssh == "" {
			ssh = "-"
		} else if ssh != "ok" {
			ssh = "FAIL"
			if note == "" {
				note = m.SSH
			}
		}
		fmt.Fprintf(tw, "%s\t%s\t%s\t%s\t%s\t%s\t%s\n", m.Name, m.State, ssh, up, wol, wd, note)
	}
	tw.Flush()
	return nil
}

func cmdAction(kind string, args []string) error {
	if len(args) == 0 || strings.HasPrefix(args[0], "-") {
		return fmt.Errorf("usage: labkeeper %s MACHINE", kind)
	}
	machine := args[0]
	fs := flag.NewFlagSet(kind, flag.ExitOnError)
	path := configFlag(fs)
	dur := fs.String("for", "", "how long, like 8h or 3d")
	reason := fs.String("reason", "", "why (shown on the status page)")
	fs.Parse(args[1:])
	cfg, err := loadConfig(*path)
	if err != nil {
		return err
	}
	secret, err := readSecret(cfg.SecretFile)
	if err != nil {
		return fmt.Errorf("reading %s (run with sudo): %w", cfg.SecretFile, err)
	}
	d := *dur
	if strings.HasSuffix(d, "d") {
		var n int
		if _, err := fmt.Sscanf(d, "%dd", &n); err == nil {
			d = fmt.Sprintf("%dh", 24*n)
		}
	}
	if kind == "pause" && d == "" {
		return fmt.Errorf("a pause needs an end: add -for 8h (or 3d)")
	}
	by := os.Getenv("SUDO_USER")
	if by == "" {
		by = os.Getenv("USER")
	}
	host, _ := os.Hostname()
	body, _ := json.Marshal(actionRequest{Machine: machine, For: d, Reason: *reason, By: by + "@" + host})
	req, err := signedRequest(secret, "POST", localURL(cfg), "/api/"+strings.ReplaceAll(kind, "-", ""), body)
	if err != nil {
		return err
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return fmt.Errorf("agent not running here? %w", err)
	}
	defer resp.Body.Close()
	out, _ := io.ReadAll(resp.Body)
	var res map[string]interface{}
	json.Unmarshal(out, &res)
	if resp.StatusCode != 200 {
		return fmt.Errorf("%v", res["error"])
	}
	switch kind {
	case "wake", "power-cycle":
		fmt.Println(res["ok"])
	default:
		var p Pause
		b, _ := json.Marshal(res["pause"])
		json.Unmarshal(b, &p)
		fmt.Printf("%s: %s\n", machine, describePause(p, time.Now()))
		fmt.Printf("told: %v\n", res["told"])
		if miss, _ := res["not_reached"].([]interface{}); len(miss) > 0 {
			fmt.Printf("not reached now (they'll learn within a minute of coming back): %v\n", miss)
		}
	}
	return nil
}
