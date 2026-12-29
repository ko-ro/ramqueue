package main

// "ramqueue on" puts the hook in front of the commands of Claude Code, "ramqueue off" takes it out again.

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"
)

// Without the program nobody is held. Exit code 2 would be a no for Claude Code: a crash is none.
const hookLine = `b="$HOME/.claude/ramqueue/ramqueue"; [ -x "$b" ] || exit 0; "$b" hook || exit 1`

var ourHook = regexp.MustCompile(`\.claude/ramqueue/ramqueue"|\.claude/ramqueue.*ramqueue\.py`) // also that of the Python version

// object is a JSON object that keeps the order of its fields: a settings file stays as its owner wrote it.
type object []field

type field struct {
	name  string
	value json.RawMessage
}

func (o *object) UnmarshalJSON(b []byte) error {
	d := json.NewDecoder(bytes.NewReader(b))
	if t, err := d.Token(); err != nil || t != json.Delim('{') {
		return errors.Join(errors.New("not a JSON object"), err)
	}
	*o = object{}
	for d.More() {
		name, err := d.Token()
		if err != nil {
			return err
		}
		f := field{name: name.(string)}
		if err := d.Decode(&f.value); err != nil {
			return err
		}
		*o = append(*o, f)
	}
	return nil
}

func (o object) MarshalJSON() ([]byte, error) {
	var b bytes.Buffer
	for i, f := range o {
		name, _ := toJSON(f.name)
		b.WriteByte("{,"[min(i, 1)])
		b.Write(name)
		b.WriteByte(':')
		b.Write(f.value)
	}
	if len(o) == 0 {
		b.WriteByte('{')
	}
	b.WriteByte('}')
	return b.Bytes(), nil
}

func (o object) get(name string, to any) error {
	if i := slices.IndexFunc(o, func(f field) bool { return f.name == name }); i >= 0 {
		return json.Unmarshal(o[i].value, to)
	}
	return nil
}

// set puts a value in the place of the old one or at the end; nil takes the field out.
func (o object) set(name string, value any) object {
	i := slices.IndexFunc(o, func(f field) bool { return f.name == name })
	if value == nil {
		if i >= 0 {
			o = slices.Delete(o, i, i+1)
		}
		return o
	}
	b, _ := toJSON(value)
	if i >= 0 {
		o[i].value = b
		return o
	}
	return append(o, field{name, b})
}

// withHook: the settings with our hook in them once, or not at all; everything else as it was.
func withHook(text []byte, on bool) ([]byte, error) {
	var all, hooks object
	var groups, keep []object
	if err := json.Unmarshal(text, &all); err != nil {
		return nil, err
	}
	if err := errors.Join(all.get("hooks", &hooks), hooks.get("PreToolUse", &groups)); err != nil {
		return nil, err
	}
	for _, g := range groups {
		var old []json.RawMessage
		if err := g.get("hooks", &old); err != nil {
			return nil, err
		}
		rest := slices.DeleteFunc(slices.Clone(old), func(h json.RawMessage) bool {
			var x struct{ Command string }
			json.Unmarshal(h, &x)
			return ourHook.MatchString(x.Command)
		})
		if len(rest) < len(old) {
			if len(rest) == 0 { // a group that held only our hook goes
				continue
			}
			g = g.set("hooks", rest)
		}
		keep = append(keep, g)
	}
	if on {
		var g object
		one, _ := toJSON([]any{map[string]any{"type": "command", "command": hookLine, "timeout": 600}})
		json.Unmarshal(slices.Concat([]byte(`{"matcher":"Bash","hooks":`), one, []byte("}")), &g)
		keep = append(keep, g)
	}
	if len(keep) > 0 {
		hooks = hooks.set("PreToolUse", keep)
	} else {
		hooks = hooks.set("PreToolUse", nil)
	}
	if len(hooks) > 0 {
		all = all.set("hooks", hooks)
	} else {
		all = all.set("hooks", nil)
	}
	raw, _ := all.MarshalJSON() // not json.Marshal: it writes < and & as codes
	var b bytes.Buffer
	if err := json.Indent(&b, raw, "", "  "); err != nil {
		return nil, err
	}
	b.WriteByte('\n')
	return b.Bytes(), nil
}

type change struct {
	path     string
	old, new []byte
}

// changes of the settings files. All are read before the first is written.
func changes(files []string, on bool) ([]change, error) {
	given := len(files) > 0
	if !given {
		home, err := os.UserHomeDir()
		if err != nil {
			return nil, err
		}
		files = []string{filepath.Join(home, ".claude", "settings.json")}
	}
	var todo []change
	for _, path := range files {
		if real, err := filepath.EvalSymlinks(path); err == nil { // a link stays a link
			path = real
		}
		if slices.ContainsFunc(todo, func(c change) bool { return c.path == path }) {
			continue
		}
		old, err := os.ReadFile(path)
		text := old
		if errors.Is(err, fs.ErrNotExist) && !given {
			text, err = []byte("{}"), nil
		}
		if err != nil {
			return nil, fmt.Errorf("%w: no settings changed", err)
		}
		next, err := withHook(text, on)
		if err != nil {
			return nil, fmt.Errorf("%s is not what it should be (%w): no settings changed", path, err)
		}
		var a, b bytes.Buffer
		json.Compact(&a, text)
		json.Compact(&b, next)
		if bytes.Equal(a.Bytes(), b.Bytes()) {
			continue
		}
		todo = append(todo, change{path, old, next})
	}
	return todo, nil
}

func replaceFile(path string, data []byte, mode fs.FileMode) error {
	f, err := os.CreateTemp(filepath.Dir(path), ".ramqueue-*") // a new file: nobody can have put a link there
	if err != nil {
		return err
	}
	defer os.Remove(f.Name()) // nothing is there any more when all went well
	_, err = f.Write(data)
	if err = errors.Join(err, f.Chmod(mode), f.Close()); err != nil {
		return err
	}
	return os.Rename(f.Name(), path)
}

func newFile(path string, data []byte, mode fs.FileMode) error {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
	if err != nil {
		return err
	}
	_, err = f.Write(data)
	return errors.Join(err, f.Close())
}

// save: a settings file is copied beside itself before it is changed.
func save(todo []change) error {
	for _, c := range todo {
		mode := fs.FileMode(0o600)
		if i, err := os.Stat(c.path); err == nil {
			mode = i.Mode().Perm()
			if err := newFile(c.path+time.Now().Format(".before-ramqueue-20060102-150405.000"), c.old, mode); err != nil {
				return err
			}
		} else if err := os.MkdirAll(filepath.Dir(c.path), 0o700); err != nil {
			return err
		}
		if err := replaceFile(c.path, c.new, mode); err != nil {
			return err
		}
		fmt.Println("changed:", c.path)
	}
	return nil
}

// works: a command that is never allowed must be refused, a light one must pass.
func works() error {
	try := func(cmd string) string {
		in, _ := toJSON(map[string]any{"cwd": "/", "tool_input": map[string]string{"command": cmd}})
		c := exec.Command("sh", "-c", hookLine)
		c.Stdin = bytes.NewReader(in)
		c.Env = slices.DeleteFunc(os.Environ(), func(e string) bool { return strings.HasPrefix(e, "RAMQUEUE_") })
		stop := time.AfterFunc(time.Minute, func() { c.Process.Kill() })
		defer stop.Stop()
		out, err := c.CombinedOutput()
		if err != nil {
			return string(out) + err.Error()
		}
		return string(out)
	}
	if bad := try(`node -e "require('jest')"`); !strings.Contains(bad, `"deny"`) {
		return fmt.Errorf("it let a forbidden command through: %q", bad)
	}
	if light := try("ls"); light != "" {
		return fmt.Errorf("it said something about ls: %q", light)
	}
	return nil
}

func installOn(files []string) error {
	beside := len(files) > 0 && files[0] == "--beside"
	if beside {
		files = files[1:]
	}
	todo, err := changes(files, true)
	if err != nil {
		return err
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return err
	}
	self, err := os.Executable()
	if err != nil {
		return err
	}
	code, err := os.ReadFile(self)
	if err != nil {
		return err
	}
	at := filepath.Join(home, ".claude", "ramqueue")
	if err := os.MkdirAll(at, 0o700); err != nil {
		return err
	}
	program, mode := filepath.Join(at, "ramqueue"), filepath.Join(at, "mode")
	oldProgram, noProgram := os.ReadFile(program)
	oldMode, noMode := os.ReadFile(mode)
	back := func(path string, data []byte, missing error, perm fs.FileMode) {
		if missing != nil {
			os.Remove(path)
		} else {
			replaceFile(path, data, perm)
		}
	}
	err = errors.Join(replaceFile(program, code, 0o755), replaceFile(mode, []byte("on\n"), 0o600))
	if err == nil {
		err = works()
	}
	if err != nil {
		back(program, oldProgram, noProgram, 0o755)
		back(mode, oldMode, noMode, 0o600)
		return fmt.Errorf("%w: everything is back as it was, no settings changed", err)
	}
	what := "on"
	if beside {
		what = "beside: it only writes down what it would say"
		if err := replaceFile(mode, []byte("beside\n"), 0o600); err != nil {
			return err
		}
	}
	if err := save(todo); err != nil {
		return err
	}
	fmt.Printf("ramqueue is %s; back: %s off\n", what, program)
	return nil
}

// installOff: first the program goes, from then on nobody is held, whatever is wrong with a settings file. What the queue has learned stays.
func installOff(files []string) error {
	home, err := os.UserHomeDir()
	if err != nil {
		return err
	}
	if err := os.Remove(filepath.Join(home, ".claude", "ramqueue", "ramqueue")); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	todo, err := changes(files, false)
	if err != nil {
		return err
	}
	if err := save(todo); err != nil {
		return err
	}
	fmt.Println("ramqueue is off")
	return nil
}
