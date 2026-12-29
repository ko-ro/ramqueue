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
		if want.Waits && !got.Waits && withoutPatterns(c) != c { // on purpose: TestASearchIsNoRun
			want.Waits = false
		}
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

// Not like Python, which took a search for these words for a test run, and wrote a worker flag into its pattern.
func TestASearchIsNoRun(t *testing.T) {
	for _, c := range []string{
		`grep -rE "foo|jest|vitest" .`,
		`ps aux | grep -E 'a|npm test|b' | head`,
		`grep -r "it's\|jest \|vitest " .`,
		`grep -rn jest\|vitest\|x .`,
		`for f in a b; do echo "== $f"; rg -e "a(b" -e "x|jest " $f; done`,
		`cat x | xargs /usr/bin/grep "npm run build"`,
		`sed -i '' 's/npm test/npm run x/' a.md`,
	} {
		if never, waits, changed := judge(c); never || waits || changed != c {
			t.Errorf("%s: waits %v, becomes %s", c, waits, changed)
		}
	}
	if never, _, _ := judge(`x=$(grep a y) node -e "require('jest')"`); !never {
		t.Error("a jest inside node -e is let through behind a search")
	}
	for c, want := range map[string]string{
		`npx jest | grep "a|jest b"`:                        `npx jest --maxWorkers=4 | grep "a|jest b"`,
		`grep "a|jest b" x; npx jest`:                       `grep "a|jest b" x; npx jest --maxWorkers=4`,
		`grep -q "a" x && npm test`:                         ``,
		`grep "$(npm test)" x`:                              ``,
		`bash -c "grep a x && npm test"`:                    ``,
		`ssh h "grep a x" && sh -c "npm test"`:              ``,
		`find . -exec grep a {} \; -exec sh -c "npm test"`:  ``,
		"# don't\ngrep 'a' x && sh -c 'npm test'":           ``,
		"grep a x # it's\nsh -c 'npm test' # it's":          ``,
		`x=$(grep a y) sh -c "npm test"`:                    ``,
		`find . -exec grep a {} + -exec sh -c "npm test" +`: ``,
		"cat <<E\nit's\nE\ngrep 'a' && sh -c 'npm test'":    ``,
	} {
		if want == "" {
			want = c
		}
		if _, waits, changed := judge(c); !waits || changed != want {
			t.Errorf("%s: waits %v, becomes %s", c, waits, changed)
		}
	}
}
