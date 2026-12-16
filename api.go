package main

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"embed"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

//go:embed web/index.html
var webFS embed.FS

const maxPause = 30 * 24 * time.Hour

type Server struct {
	cfg      *Config
	mon      *Monitor
	store    *Store
	secret   []byte
	password []byte
	client   *http.Client
}

func sign(secret []byte, ts, method, path string, body []byte) string {
	m := hmac.New(sha256.New, secret)
	fmt.Fprintf(m, "%s\n%s\n%s\n", ts, method, path)
	m.Write(body)
	return hex.EncodeToString(m.Sum(nil))
}

// signedRequest builds a request another agent (or the CLI) will accept.
func signedRequest(secret []byte, method, url, path string, body []byte) (*http.Request, error) {
	req, err := http.NewRequest(method, url+path, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	ts := strconv.FormatInt(time.Now().Unix(), 10)
	req.Header.Set("X-Labkeeper-Time", ts)
	req.Header.Set("X-Labkeeper-Sig", sign(secret, ts, method, path, body))
	req.Header.Set("Content-Type", "application/json")
	return req, nil
}

// authorized reports whether a write request carries a valid signature
// (agents and the CLI) or the lab password (the status page).
func (s *Server) authorized(r *http.Request, body []byte) (bool, string) {
	if sig := r.Header.Get("X-Labkeeper-Sig"); sig != "" && len(s.secret) > 0 {
		ts := r.Header.Get("X-Labkeeper-Time")
		sec, err := strconv.ParseInt(ts, 10, 64)
		if err != nil {
			return false, "bad time"
		}
		if d := time.Since(time.Unix(sec, 0)); d > 2*time.Minute || d < -2*time.Minute {
			return false, "clock skew over 2 minutes; check NTP"
		}
		want := sign(s.secret, ts, r.Method, r.URL.Path, body)
		if hmac.Equal([]byte(want), []byte(sig)) {
			return true, "agent"
		}
		return false, "bad signature (are the secret files the same?)"
	}
	if pw := r.Header.Get("X-Labkeeper-Password"); pw != "" && !s.cfg.Features.Buttons {
		return false, "buttons are turned off on this machine (features.buttons); use the labkeeper command"
	}
	if pw := r.Header.Get("X-Labkeeper-Password"); pw != "" && len(s.password) > 0 {
		if subtle.ConstantTimeCompare([]byte(pw), s.password) == 1 {
			return true, "page"
		}
		return false, "wrong lab password"
	}
	return false, "this needs the lab password"
}

func writeJSON(w http.ResponseWriter, code int, v interface{}) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	json.NewEncoder(w).Encode(v)
}

func errJSON(w http.ResponseWriter, code int, msg string) {
	writeJSON(w, code, map[string]string{"error": msg})
}

type ClusterResponse struct {
	Lab      string     `json:"lab"`
	Self     string     `json:"self"`
	DryRun   bool       `json:"dry_run"`
	Now      time.Time  `json:"now"`
	Machines []PeerView `json:"machines"`
	Events   []Event    `json:"events"`
	Version  string     `json:"version"`
	Features Features   `json:"features"`
}

type actionRequest struct {
	Machine string `json:"machine"`
	For     string `json:"for,omitempty"` // e.g. "8h"
	Reason  string `json:"reason,omitempty"`
	By      string `json:"by,omitempty"`
	// Set when another agent passes a pause along; it is not passed on again.
	Gossip *Pause `json:"gossip,omitempty"`
}

func (s *Server) routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/" {
			http.NotFound(w, r)
			return
		}
		if !s.cfg.Features.StatusPage {
			http.Error(w, "The status page is turned off on this machine (features.status_page).", 404)
			return
		}
		b, _ := webFS.ReadFile("web/index.html")
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Write(b)
	})
	mux.HandleFunc("/api/self", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, 200, s.mon.SelfInfo())
	})
	mux.HandleFunc("/api/cluster", func(w http.ResponseWriter, r *http.Request) {
		ev := s.store.Events()
		if len(ev) > 100 {
			ev = ev[len(ev)-100:]
		}
		sort.Slice(ev, func(i, j int) bool { return ev[i].At.After(ev[j].At) })
		writeJSON(w, 200, ClusterResponse{Lab: s.cfg.Lab, Self: s.mon.self, DryRun: s.cfg.DryRun, Now: time.Now().UTC(),
			Machines: s.mon.Views(), Events: ev, Version: version, Features: s.cfg.Features})
	})
	mux.HandleFunc("/api/pause", s.handleAction("pause"))
	mux.HandleFunc("/api/resume", s.handleAction("resume"))
	mux.HandleFunc("/api/wake", s.handleAction("wake"))
	mux.HandleFunc("/api/powercycle", s.handleAction("powercycle"))
	return mux
}

func (s *Server) handleAction(kind string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			errJSON(w, 405, "POST only")
			return
		}
		body, err := io.ReadAll(io.LimitReader(r.Body, 1<<16))
		if err != nil {
			errJSON(w, 400, err.Error())
			return
		}
		ok, who := s.authorized(r, body)
		if !ok {
			errJSON(w, 403, who)
			return
		}
		var req actionRequest
		if err := json.Unmarshal(body, &req); err != nil {
			errJSON(w, 400, "bad JSON: "+err.Error())
			return
		}
		if req.Gossip != nil {
			if who != "agent" {
				errJSON(w, 403, "only agents pass pauses along")
				return
			}
			if s.cfg.machine(req.Gossip.Machine) == nil {
				errJSON(w, 400, "unknown machine")
				return
			}
			if s.store.MergePause(*req.Gossip) {
				s.store.AddEvent(req.Gossip.Machine, "pause", "%s", describePause(*req.Gossip, time.Now()))
			}
			writeJSON(w, 200, map[string]string{"ok": s.mon.self})
			return
		}
		if s.cfg.machine(req.Machine) == nil {
			errJSON(w, 400, fmt.Sprintf("no machine %q", req.Machine))
			return
		}
		by := strings.TrimSpace(req.By)
		if by == "" {
			by = "someone"
		}
		if len(by) > 40 {
			by = by[:40]
		}
		if len(req.Reason) > 200 {
			req.Reason = req.Reason[:200]
		}
		now := time.Now().UTC()
		switch kind {
		case "wake":
			if err := s.mon.ManualWake(req.Machine, by); err != nil {
				errJSON(w, 409, err.Error())
				return
			}
			writeJSON(w, 200, map[string]string{"ok": "wake sent from " + s.mon.self})
		case "powercycle":
			if err := s.mon.ManualPowerCycle(req.Machine, by); err != nil {
				errJSON(w, 409, err.Error())
				return
			}
			writeJSON(w, 200, map[string]string{"ok": fmt.Sprintf("power cycle started from %s: plug off for %s, then on", s.mon.self, s.cfg.Power.OffFor.Duration)})
		case "pause", "resume":
			p := Pause{Machine: req.Machine, Reason: req.Reason, By: by, SetAt: now, Until: now}
			if kind == "pause" {
				d, err := time.ParseDuration(req.For)
				if err != nil || d <= 0 {
					errJSON(w, 400, "pause needs a length, like 8h")
					return
				}
				if d > maxPause {
					errJSON(w, 400, "pauses are at most 30 days (720h)")
					return
				}
				p.Until = now.Add(d)
			}
			s.store.MergePause(p)
			s.store.AddEvent(p.Machine, "pause", "%s", describePause(p, now))
			acks, misses := s.pushPause(p)
			writeJSON(w, 200, map[string]interface{}{"pause": p, "told": acks, "not_reached": misses})
		}
	}
}

// pushPause tells every other agent about a pause straight away, so a
// machine paused just before it is shut down is not woken again.
func (s *Server) pushPause(p Pause) (acks, misses []string) {
	body, _ := json.Marshal(actionRequest{Gossip: &p})
	var mu sync.Mutex
	var wg sync.WaitGroup
	for i := range s.cfg.Machines {
		m := &s.cfg.Machines[i]
		if m.Name == s.mon.self {
			continue
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			req, err := signedRequest(s.secret, "POST", s.cfg.agentURL(m), "/api/pause", body)
			ok := false
			if err == nil {
				if resp, err := s.client.Do(req); err == nil {
					ok = resp.StatusCode == 200
					resp.Body.Close()
				}
			}
			mu.Lock()
			if ok {
				acks = append(acks, m.Name)
			} else {
				misses = append(misses, m.Name)
			}
			mu.Unlock()
		}()
	}
	wg.Wait()
	sort.Strings(acks)
	sort.Strings(misses)
	return
}

func readSecret(path string) ([]byte, error) {
	if path == "" {
		return nil, nil
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return bytes.TrimSpace(b), nil
}

func slackAlerter(path string, lab string) func(string) {
	url, err := readSecret(path)
	if err != nil || len(url) == 0 {
		return func(string) {}
	}
	c := &http.Client{Timeout: 10 * time.Second}
	return func(msg string) {
		body, _ := json.Marshal(map[string]string{"text": "[" + lab + " labkeeper] " + msg})
		resp, err := c.Post(string(url), "application/json", bytes.NewReader(body))
		if err == nil {
			resp.Body.Close()
		}
	}
}
