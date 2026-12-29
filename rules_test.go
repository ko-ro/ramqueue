package main

import (
	"bufio"
	"compress/gzip"
	"encoding/json"
	"io"
	"os"
	"reflect"
	"strings"
	"testing"
)

type said struct {
	Cmd     string   `json:"cmd"`
	Never   bool     `json:"never"`
	Waits   bool     `json:"waits"`
	Changed string   `json:"changed"`
	Kind    string   `json:"kind"`
	Plain   string   `json:"plain"`
	Shown   string   `json:"shown"`
	Sum     uint32   `json:"sum"`
	Line    uint32   `json:"line"`
	Parts   []string `json:"parts"`
	Lines   []uint32 `json:"lines"`
}

// What rules.py and ramqueue.py say about command lines: testdata/record_text.py. RAMQUEUE_COMMANDS: a file with such answers for other
// commands, one a line.
func TestReadsCommandsLikePython(t *testing.T) {
	var from io.Reader
	raw, err := os.Open("testdata/commands.json.gz")
	if other := os.Getenv("RAMQUEUE_COMMANDS"); other != "" {
		raw, err = os.Open(other)
		from = raw
	}
	if err != nil {
		t.Fatal(err)
	}
	defer raw.Close()
	if from == nil {
		if from, err = gzip.NewReader(raw); err != nil {
			t.Fatal(err)
		}
	}
	lines, count, wrong := bufio.NewScanner(from), 0, 0
	lines.Buffer(nil, 1<<26)
	for lines.Scan() {
		var want struct {
			said
			Process string
			Holds   bool
		}
		if err := json.Unmarshal(lines.Bytes(), &want); err != nil {
			t.Fatal(err)
		}
		count++
		if want.Process != "" {
			name := strings.Fields(want.Process)[0]
			if got := holdsSlot(&Proc{Comm: name[strings.LastIndexByte(name, '/')+1:], Args: want.Process}); got != want.Holds {
				t.Errorf("%s: holds %v", want.Process, got)
			}
			continue
		}
		c := want.Cmd
		got := said{Cmd: c, Kind: kindOf(c), Plain: plain(c), Line: lineSum(c), Lines: append([]uint32{}, linesIn(c)...)}
		got.Never, got.Waits, got.Changed = judge(c)
		got.Shown, got.Sum, got.Parts = shown(got.Plain), textSum(got.Plain), splitter.Split(got.Plain, -1)
		if !reflect.DeepEqual(got, want.said) {
			if wrong++; wrong <= 8 {
				a, _ := json.Marshal(got)
				b, _ := json.Marshal(want.said)
				t.Errorf("\n go     %s\n python %s", a, b)
			}
		}
	}
	if err := lines.Err(); err != nil || count == 0 {
		t.Fatal("nothing read", err)
	}
	t.Log(count, "commands, wrong:", wrong)
}
