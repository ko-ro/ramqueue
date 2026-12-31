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

// What the Python version (branch first-version) says about command lines. RAMQUEUE_COMMANDS: a file with such answers for other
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
			if strings.Contains(want.Process, "jest -w ") {
				continue // on purpose: TestInstallsAndWorkersHoldAPlace
			}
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
		if want.Waits && !got.Waits && withoutPatterns(withoutTexts(c)) != c { // on purpose: TestASearchIsNoRun, TestATextIsNoRun
			want.Waits = false
		}
		if capped := " --maxWorkers=4"; withoutTexts(c) != c && strings.ReplaceAll(got.Changed, capped, "") == strings.ReplaceAll(want.Changed, capped, "") {
			want.Changed = got.Changed // a text keeps its words
		}
		if strings.HasSuffix(c, "\njest -i'") {
			want.Changed = c // Python does not see the flag before a quote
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

// Not like Python, which held these too, and wrote the worker flag into the text.
func TestATextIsNoRun(t *testing.T) {
	for _, c := range []string{
		"git commit -m \"$(cat <<'EOF'\nFix it's flaky go test, run npx jest in CI\nEOF\n)\"",
		"cd a && git add x && git commit -F - <<EOF\nnpm test\nEOF",
		"cat > R.md <<'EOF'\nnpx jest\nnpm test\nEOF\ngit add R.md",
		"gh pr create --title x --body \"$(cat <<'EOF'\nran npx jest\nEOF\n)\"",
	} {
		if never, waits, changed := judge(c); never || waits || changed != c {
			t.Errorf("%s: waits %v, becomes %s", c, waits, changed)
		}
	}
	for c, want := range map[string]string{
		"git commit -m \"use npx jest here\" && npx jest":    "git commit -m \"use npx jest here\" && npx jest --maxWorkers=4",
		"git commit -F - <<E && npm test\nnpx jest\nE":       "",
		"git commit -F - <<E\nnpx jest\nE\nnpx jest":         "git commit -F - <<E\nnpx jest\nE\nnpx jest --maxWorkers=4",
		"cat > a.sh <<E\nnpx jest\nE\nsh a.sh":               "cat > a.sh <<E\nnpx jest --maxWorkers=4\nE\nsh a.sh",
		"cat > a.sh <<E\nnpm test\nE\nchmod +x a.sh; ./a.sh": "",
		"cat <<E | sh\nnpm test\nE":                          "",
		"bash -c \"$(cat <<E\nnpm test\nE\n)\"":              "",
	} {
		if want == "" {
			want = c
		}
		if _, waits, changed := judge(c); !waits || changed != want {
			t.Errorf("%s: waits %v, becomes %s", c, waits, changed)
		}
	}
}

func TestAWorkerFlagIsSeen(t *testing.T) {
	for c, flag := range map[string]bool{
		"npx jest \\\n  --runInBand":           false,
		"npx jest -t \"a|b\" --runInBand":      false,
		"npx jest -t 'a;b' --maxWorkers=2":     false,
		"npx jest -t 'a|b'; x --maxWorkers=2":  true,
		"bash -c \"npx jest -i\"":              false,
		"npx jest \\\n  a && y --maxWorkers=2": true,
	} {
		want := c
		if flag {
			want = strings.Replace(c, "npx jest", "npx jest --maxWorkers=4", 1)
		}
		if _, _, changed := judge(c); changed != want {
			t.Errorf("%s becomes %s", c, changed)
		}
	}
}

func TestInstallsAndWorkersHoldAPlace(t *testing.T) {
	for args, want := range map[string]bool{
		"node /usr/local/bin/pnpm install":        true,
		"node /usr/local/bin/pnpm -C app install": true,
		"npm i":                                  true,
		"npm install -w packages/app":            true,
		"node /usr/local/bin/yarn":               true,
		"node /x/yarn.js install":                true,
		"node /usr/local/bin/pnpm run dev":       false,
		"node /usr/local/bin/yarn dev":           false,
		"node /r/node_modules/.bin/jest -w 4":    true,
		"node /r/node_modules/.bin/jest --watch": false,
		"node /r/node_modules/.bin/vitest -w":    false,
		"node /r/node_modules/.bin/tsc -p . -w":  false,
	} {
		if holdsSlot(&Proc{Comm: "node", Args: args}) != want {
			t.Errorf("%s: want %v", args, want)
		}
	}
}

func TestJestAndVitestByTheirNodePathAreCalls(t *testing.T) {
	for c, want := range map[string]string{
		"node node_modules/jest/bin/jest.js":                           "node node_modules/jest/bin/jest.js --maxWorkers=4",
		"node --experimental-vm-modules node_modules/jest/bin/jest.js": "node --experimental-vm-modules node_modules/jest/bin/jest.js --maxWorkers=4",
		"node ./node_modules/jest-cli/bin/jest.js --runInBand":         "node ./node_modules/jest-cli/bin/jest.js --runInBand",
		"node node_modules/vitest/vitest.mjs run":                      "node node_modules/vitest/vitest.mjs run",
	} {
		if _, waits, changed := judge(c); !waits || changed != want {
			t.Errorf("%s: waits %v, becomes %s", c, waits, changed)
		}
	}
	for _, c := range []string{"grep jest.js package.json", "cat node_modules/jest/bin/jest.js", "ls node_modules/vitest/"} {
		if never, waits, changed := judge(c); never || waits || changed != c {
			t.Errorf("%s: never %v, waits %v, becomes %s", c, never, waits, changed)
		}
	}
}
