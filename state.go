package main

import (
	"encoding/json"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// Pause stops wakes for a machine (and health reboots on it) until Until.
// Every pause has an end time. A resume is stored as a pause whose Until
// is the moment it was lifted, so the newest entry always wins when
// agents swap their tables.
type Pause struct {
	Machine string    `json:"machine"`
	Until   time.Time `json:"until"`
	Reason  string    `json:"reason"`
	By      string    `json:"by"`
	SetAt   time.Time `json:"set_at"`
}

func (p Pause) Active(now time.Time) bool { return now.Before(p.Until) }

type Event struct {
	At      time.Time `json:"at"`
	Machine string    `json:"machine"`
	Kind    string    `json:"kind"`
	Text    string    `json:"text"`
}

type persisted struct {
	Pauses        map[string]Pause `json:"pauses"`
	HealthReboots []time.Time      `json:"health_reboots"`
	Events        []Event          `json:"events"`
}

type Store struct {
	mu   sync.Mutex
	path string
	p    persisted
}

const maxEvents = 300

func openStore(dir string) (*Store, error) {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, err
	}
	s := &Store{path: filepath.Join(dir, "state.json")}
	s.p.Pauses = map[string]Pause{}
	b, err := os.ReadFile(s.path)
	if err == nil {
		if err := json.Unmarshal(b, &s.p); err != nil {
			log.Printf("state file unreadable, starting fresh: %v", err)
			s.p = persisted{Pauses: map[string]Pause{}}
		}
		if s.p.Pauses == nil {
			s.p.Pauses = map[string]Pause{}
		}
	}
	return s, nil
}

func (s *Store) saveLocked() {
	b, _ := json.MarshalIndent(s.p, "", "  ")
	tmp := s.path + ".tmp"
	if err := os.WriteFile(tmp, b, 0o644); err != nil {
		log.Printf("saving state: %v", err)
		return
	}
	if err := os.Rename(tmp, s.path); err != nil {
		log.Printf("saving state: %v", err)
	}
}

// MergePause keeps whichever entry was set last. It returns true if it changed anything.
func (s *Store) MergePause(p Pause) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	old, ok := s.p.Pauses[p.Machine]
	if ok && !p.SetAt.After(old.SetAt) {
		return false
	}
	s.p.Pauses[p.Machine] = p
	s.saveLocked()
	return true
}

func (s *Store) Pauses() map[string]Pause {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make(map[string]Pause, len(s.p.Pauses))
	for k, v := range s.p.Pauses {
		out[k] = v
	}
	return out
}

func (s *Store) PausedUntil(machine string, now time.Time) (Pause, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	p, ok := s.p.Pauses[machine]
	if !ok || !p.Active(now) {
		return Pause{}, false
	}
	return p, true
}

func (s *Store) AddEvent(machine, kind, format string, args ...interface{}) {
	e := Event{At: time.Now().UTC(), Machine: machine, Kind: kind, Text: fmt.Sprintf(format, args...)}
	log.Printf("[%s] %s: %s", kind, machine, e.Text)
	s.mu.Lock()
	defer s.mu.Unlock()
	s.p.Events = append(s.p.Events, e)
	if len(s.p.Events) > maxEvents {
		s.p.Events = s.p.Events[len(s.p.Events)-maxEvents:]
	}
	s.saveLocked()
}

func (s *Store) Events() []Event {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]Event(nil), s.p.Events...)
}

func (s *Store) RecordHealthReboot(t time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.p.HealthReboots = append(s.p.HealthReboots, t)
	if len(s.p.HealthReboots) > 20 {
		s.p.HealthReboots = s.p.HealthReboots[len(s.p.HealthReboots)-20:]
	}
	s.saveLocked()
}

func (s *Store) HealthReboots() []time.Time {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]time.Time(nil), s.p.HealthReboots...)
}
