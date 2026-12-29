package main

// The files: one state under one lock, and the recorder.

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

const fileMax = 5e6 // bytes of the recorder's file, then it is put aside

var dir = func() string {
	if d := os.Getenv("RAMQUEUE_DIR"); d != "" {
		return d
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".claude", "ramqueue")
}()

func clock() float64 { return float64(time.Now().UnixMicro()) / 1e6 }

func toJSON(v any) ([]byte, error) {
	var b bytes.Buffer
	e := json.NewEncoder(&b)
	e.SetEscapeHTML(false)
	err := e.Encode(v)
	return b.Bytes(), err
}

func privateDir() error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return os.Chmod(dir, 0o700) // commands of all projects are in here
}

// tryLock gives the lock of this name, nil while somebody else has it. Closing the file gives it back.
func tryLock(name string) (*os.File, error) {
	if err := privateDir(); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(filepath.Join(dir, name), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, err
	}
	if err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) || errors.Is(err, syscall.EINTR) {
			err = nil
		}
		return nil, err
	}
	return f, nil
}

// queue gives the state to change, for one short change by one process at a time. After an error of the change nothing is written.
func queue(change func(*State) error) error {
	end := time.Now().Add(20 * time.Second)
	var lock *os.File
	for {
		var err error
		if lock, err = tryLock("state.lock"); err != nil {
			return err
		}
		if lock != nil {
			break
		}
		if time.Now().After(end) {
			return errors.New("the queue's lock is held for 20 s")
		}
		time.Sleep(50 * time.Millisecond)
	}
	defer lock.Close()
	path := filepath.Join(dir, "state.json")
	st, err := readState()
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		var pathErr *fs.PathError
		if errors.As(err, &pathErr) {
			return err
		}
		// a broken file: a new one; every live owner puts its run in again at its next look
		if err := os.Rename(path, path+".bad"); err != nil {
			return err
		}
	}
	if err := change(st); err != nil {
		return err
	}
	b, err := toJSON(st)
	if err != nil {
		return err
	}
	if err := os.WriteFile(path+".tmp", b, 0o600); err != nil {
		return err
	}
	return os.Rename(path+".tmp", path)
}

// readState is the state as it is on the disk; an empty one with an error.
func readState() (*State, error) {
	b, err := os.ReadFile(filepath.Join(dir, "state.json"))
	if err != nil {
		return &State{}, err
	}
	st := &State{}
	if err := json.Unmarshal(b, st); err != nil {
		return &State{}, err
	}
	for _, e := range st.Runs {
		if e == nil || e.Cls < 0 || e.Cls >= len(class) {
			return &State{}, errors.New("a run without sense")
		}
	}
	return st, nil
}

// write puts one line into the recorder's file.
func (r Record) write() error {
	if err := privateDir(); err != nil {
		return err
	}
	path := filepath.Join(dir, "runs.jsonl")
	tooBig := func() bool { i, err := os.Stat(path); return err == nil && i.Size() > fileMax }
	if tooBig() {
		if lock, _ := tryLock("append.lock"); lock != nil { // one puts it aside, whoever comes meanwhile just writes
			if tooBig() { // still: a second one would put the new file over the old history
				os.Rename(path, path+".1")
			}
			lock.Close()
		}
	}
	b, err := toJSON(r)
	if err != nil {
		return err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = f.Write(b)
	return err
}

// records: what was recorded since then, the oldest first.
func records(since float64) []Record {
	var got []Record
	for _, name := range []string{"runs.jsonl.1", "runs.jsonl"} {
		f, err := os.Open(filepath.Join(dir, name))
		if err != nil {
			continue
		}
		lines := bufio.NewScanner(f)
		lines.Buffer(nil, 1<<22)
		for lines.Scan() {
			var r Record
			if json.Unmarshal(lines.Bytes(), &r) == nil && r.At >= since {
				got = append(got, r)
			}
		}
		f.Close()
	}
	return got
}

// mode: "on"; "beside": the hook lets everything through and writes down what it would have said; anything else is "off".
func mode() string {
	b, _ := os.ReadFile(filepath.Join(dir, "mode"))
	if m := strings.TrimSpace(string(b)); m == "on" || m == "beside" {
		return m
	}
	return "off"
}

// note writes down what the hook would have said beside another queue.
func note(p *place, turn bool, why string, took time.Duration) error {
	path := filepath.Join(dir, "beside.jsonl")
	if i, err := os.Stat(path); err == nil && i.Size() > fileMax {
		return nil // days are enough
	}
	row := map[string]any{"at": clock(), "turn": turn, "why": why, "ms": took.Milliseconds()}
	if e := p.e; e != nil {
		row["kind"], row["label"], row["cmd"], row["gb"], row["cores"], row["cls"] = e.Kind, e.Label, e.Cmd, e.GB, e.Cores, class[e.Cls]
	}
	b, err := toJSON(row)
	if err != nil {
		return err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	_, err = f.Write(b)
	return errors.Join(err, f.Close())
}
