package main

// What is heavy, and what a command is. Patterns of your own need no change here: ownrules.go.
//
//   - Heavy: a whole test suite (jest, vitest, npm/pnpm/yarn test, go test), an install, a build or type check of a whole project, a
//     playwright run. It waits for a place.
//   - Light: a jest or vitest run aimed at named test files, "tsc a.ts b.ts", a script whose name ends in ":fast". It does not wait.
//   - A jest call without a worker flag gets --maxWorkers=4, also a light one.
//   - Never allowed: jest or vitest loaded inside "node -e". Each forked worker inherits -e and starts a whole new run, a fork bomb.
//
// Go's regexp cannot look ahead or behind, so what may stand beside a match is asked in code after it. The answers are checked against
// those of the Python version (testdata/commands.json.gz).

import (
	"hash/crc32"
	"regexp"
	"slices"
	"strings"
)

// Where a command can start: at the beginning of a line or of a part of it (VAR=x may stand before it), or behind a runner.
const (
	// node_modules/jest/bin/jest.js and node_modules/vitest/vitest.mjs started by node are jest and vitest too
	behind = `\b(?:npx(?:\s+-\S+)*|pnpm|yarn|exec|timeout\s+\d+)\s+|node_modules/\.bin/` +
		`|\bnode(?:\s+-\S+)*\s+\S*node_modules/(?:jest(?:-cli)?/bin/|vitest/)`
	startAt = `(?:(?:^|[;&|(\n])\s*(?:[A-Za-z_]\w*=\S*\s+)*|` + behind + `)`
	// npm, pnpm or yarn with their options, up to the name of the script
	pm = `(?:npm|pnpm|yarn)\s+(?:(?:run|(?:--filter|-F|--prefix|--dir|-C|--workspace|-w)\s+\S+|-\S+)\s+)*`
	// one shell word
	value = `(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|[^\s'"\\])*`
)

var (
	heavyCall = regexp.MustCompile(startAt + `(?:jest|vitest)\b` +
		`|\b` + pm + `t(?:\s|$)` +
		`|` + startAt + pm + `(?:ci|i|install)(?:[\s;&|)]|$)` +
		`|` + startAt + `yarn\s*(?:$|[;&|\n])` +
		`|\b(?:npm ci|pnpm install|yarn install|go test)\b`)
	testScript  = regexp.MustCompile(`\b` + pm + `(test\b[\w:-]*|[\w:-]*test:(?:unit|integration)[\w:-]*)`)
	buildScript = regexp.MustCompile(`\b` + pm + `([\w:-]*(?:build|typecheck|type-check)[\w:-]*)|` + startAt + `next\s+build\b|\bplaywright\s+test\b`)
	// Aimed at named files: seconds, a few workers.
	targeted  = regexp.MustCompile(`\.(?:spec|test)\.[cm]?[jt]s\b|--runTestsByPath|(?:^|\s)-t\s|--testNamePattern`)
	tscCall   = regexp.MustCompile(startAt + "tsc")
	tsFile    = regexp.MustCompile(`^[^-\s]\S*\.[cm]?tsx?$`)
	nodeEval  = regexp.MustCompile(`\bnode\b[^\n;&|]*?\s(?:-e|-p|--eval|--print)\b[^\n]*?(?:require|import)\s*\(\s*['"](?:jest-cli|jest|@jest/core|vitest)(?:/[^'"]*)?['"]`)
	jestCall  = regexp.MustCompile(`(?:(` + behind + `)|(?:^|[;&|(\n])[ \t]*)jest`)
	jsSuffix  = regexp.MustCompile(`^\.[cm]?js`) // node_modules/jest/bin/jest.js
	workers   = regexp.MustCompile(`--maxWorkers|(?:^|\s)-w\s|--runInBand|(?:^|\s)-i(?:\s|$)`)
	cmdEnd    = regexp.MustCompile(`;|&&|\|\|?|\n`) // 2>&1 is none
	heredoc   = regexp.MustCompile(`<<(-?)[ \t]*(?:'([A-Za-z_][\w.-]*)'|"([A-Za-z_][\w.-]*)"|([A-Za-z_][\w.-]*))`)
	shellHere = regexp.MustCompile(`(?:^|[\s;&|(/])(?:ba|z|da|k)?sh(?:\s+-\w+)*\s*$`) // a shell reads the heredoc as commands
	// Commands that only talk about a heavy run and start none themselves.
	message = regexp.MustCompile(`^\s*(?:git\s+commit|gh\s+(?:pr|issue|api)|glab\s+(?:mr|issue|api))\s`)

	// Heavy processes: the node at the root of a run, not the workers of jest.
	runningNode = regexp.MustCompile(`/(?:jest|vitest)(?:\.m?js)?(?:\s|$)|jest(?:-cli)?/bin/jest|vitest\.mjs|\snode --test` +
		`|\b(?:npm|pnpm|yarn)(?:\.c?js)?(?:\s+(?:(?:--filter|-F|--prefix|--dir|-C|--workspace|-w)\s+\S+|-\S+))*\s+(?:ci|i|install)(?:\s|$)|/yarn(?:\.c?js)?\s*$` +
		`|/tsc(?:\s|$)|typescript/bin/tsc\b|next/dist/bin/next build|/next build\b|playwright test`)
	runningGo = regexp.MustCompile(`^(?:\S*/)?go test\b`)
	watcher   = regexp.MustCompile(`(?:^|\s)--watch(?:\s|$)|\b(?:tsc|vitest)(?:\.m?js)?\s(?:.*\s)?-w(?:\s|$)`) // -w of jest: workers; of npm: a workspace
)

// holdsSlot: whether this process is the root of a heavy run. One that hangs is left out elsewhere (Run.Idle).
func holdsSlot(p *Proc) bool {
	if watcher.MatchString(p.Args) {
		return false // it never ends
	}
	return runningGo.MatchString(p.Args) || p.Comm == "node" && (runningNode.MatchString(" "+p.Args) || own("process", p.Args)) && !strings.Contains(p.Args, "jest-worker")
}

// dataSpans: heredoc bodies fed to anything but a shell are text, not commands. Only a heredoc whose end line is found counts, and only
// the first one on a line. Anything unsure stays code, so a real jest call is still capped.
func dataSpans(cmd string) [][2]int {
	var spans [][2]int
	lastLine := -1
	for _, m := range heredoc.FindAllStringSubmatchIndex(cmd, -1) {
		at := m[0]
		line := strings.LastIndexByte(cmd[:at], '\n') + 1
		if at > 0 && cmd[at-1] == '<' || within(spans, at) || line == lastLine {
			continue
		}
		lastLine = line
		nl := strings.IndexByte(cmd[m[1]:], '\n')
		if nl < 0 || shellHere.MatchString(cmd[line:at]) {
			continue
		}
		name := ""
		for g := 4; g < 10; g += 2 {
			if m[g] >= 0 {
				name = cmd[m[g]:m[g+1]]
			}
		}
		body := m[1] + nl + 1
		for pos := body; pos <= len(cmd); {
			text, _, more := strings.Cut(cmd[pos:], "\n")
			if m[2] < m[3] { // <<-
				text = strings.TrimLeft(text, "\t")
			}
			if text == name {
				spans = append(spans, [2]int{body, pos})
				break
			}
			if !more {
				break
			}
			pos += strings.IndexByte(cmd[pos:], '\n') + 1
		}
	}
	return spans
}

func within(spans [][2]int, at int) bool {
	return slices.ContainsFunc(spans, func(s [2]int) bool { return s[0] <= at && at < s[1] })
}

func isFast(script string) bool { return strings.HasSuffix(script, ":fast") }

// heavyBuild: a tsc of a whole project, a build or a browser run.
func heavyBuild(cmd string) bool {
	data := dataSpans(cmd)
	for _, re := range ownRules()["heavy"] {
		if slices.ContainsFunc(re.FindAllStringIndex(cmd, -1), func(m []int) bool { return !within(data, m[0]) }) {
			return true
		}
	}
	for _, m := range buildScript.FindAllStringSubmatchIndex(cmd, -1) {
		if !within(data, m[0]) && !(m[2] >= 0 && isFast(cmd[m[2]:m[3]])) {
			return true
		}
	}
	for _, m := range tscCall.FindAllStringIndex(cmd, -1) {
		args := cmd[m[1]:]
		if within(data, m[0]) || args != "" && (isWord(args[0]) || args[0] == '.' || args[0] == '-') { // tsconfig, tsc-alias
			continue
		}
		if i := strings.IndexAny(args, ";&|\n"); i >= 0 {
			args = args[:i]
		}
		if !slices.ContainsFunc(strings.Fields(args), tsFile.MatchString) {
			return true
		}
	}
	return false
}

func isWord(c byte) bool {
	return c == '_' || '0' <= c && c <= '9' || 'a' <= c|32 && c|32 <= 'z'
}

func callsSuite(cmd string) bool {
	return heavyCall.MatchString(cmd) || slices.ContainsFunc(testScript.FindAllStringSubmatch(cmd, -1), func(m []string) bool { return !isFast(m[1]) })
}

// heavySuite: a whole test suite or an install. Each command of the line for itself: a test file named in one does not make another light.
func heavySuite(cmd string) bool {
	return slices.ContainsFunc(cmdEnd.Split(strings.ReplaceAll(cmd, "\\\n", " "), -1), func(part string) bool {
		return callsSuite(part) && !targeted.MatchString(part) && !own("light", part)
	})
}

// withoutMessages is cmd with its message calls painted over, byte for byte: what is left is what can run. Anything unsure (heredoc, "$(", a backtick or an
// open quote) leaves cmd whole, so a real heavy run is still held.
func withoutMessages(cmd string) string {
	for _, x := range []string{"<<", "$(", "`", "<(", ">("} {
		if strings.Contains(cmd, x) {
			return cmd
		}
	}
	var out strings.Builder
	from, quote := 0, byte(0)
	part := func(to int) {
		x := cmd[from:to]
		if message.MatchString(x) || own("message", x) {
			x = strings.Repeat(" ", len(x))
		}
		out.WriteString(x)
	}
	for i := 0; i < len(cmd); i++ {
		c := cmd[i]
		switch {
		case c == '\\' && quote != '\'' && i+1 < len(cmd):
			i++
		case quote != 0:
			if c == quote {
				quote = 0
			}
		case c == '\'' || c == '"':
			quote = c
		case c == ';' || c == '|' || c == '\n' || c == '&' && (i == 0 || cmd[i-1] != '<' && cmd[i-1] != '>'): // "2>&1" ends nothing
			part(i)
			out.WriteByte(c)
			from = i + 1
		}
	}
	if quote != 0 {
		return cmd
	}
	part(len(cmd))
	return out.String()
}

var search = regexp.MustCompile("(?:^|[\\s(])(?:\\S*/)?(?:[ef]?grep|rg|ag|ack|sed)\\s[^();+`]*$")

// withoutPatterns is cmd with what a search looks for painted over, byte for byte: grep "jest|npm test" starts no tests. Anything unsure
// (a heredoc, a comment, an open quote, "$(" or a backtick inside the quotes) stays as it is, so a real heavy run is still held.
func withoutPatterns(cmd string) string {
	if strings.Contains(cmd, "<<") {
		return cmd
	}
	b := []byte(cmd)
	var bare []byte // this command so far, without what is in quotes
	for i := 0; i < len(cmd); i++ {
		c, end := cmd[i], i+1
		switch {
		case c == '\\' && end < len(cmd):
			end++
			if search.Match(bare) {
				b[i], b[i+1] = 'x', 'x'
			}
			bare = append(bare, cmd[i+1])
		case c == '\'' || c == '"':
			for end < len(cmd) && cmd[end] != c {
				if cmd[end] == '\\' && c == '"' {
					end++
				}
				end++
			}
			if end >= len(cmd) {
				return cmd
			}
			if in := cmd[i+1 : end]; search.Match(bare) && (c == '\'' || !strings.Contains(in, "$(") && !strings.Contains(in, "`")) {
				copy(b[i+1:], strings.Repeat("x", len(in)))
			}
			end++
		case c == '#' && (i == 0 || strings.IndexByte(" \t\n;|&(", cmd[i-1]) >= 0):
			return cmd // an apostrophe in a comment opens no quote
		case strings.IndexByte(";|&\n", c) >= 0:
			bare = bare[:0]
		default:
			bare = append(bare, c)
		}
		i = end - 1
	}
	return string(b)
}

var (
	// A heredoc on one of these lines is text: a file, or the message of a commit or a request.
	writesText = regexp.MustCompile("^(?:[^(`]*(?:&&|;)\\s*)?\\s*(?:cat|tee)\\s[^|;&(`]*$")
	saysText   = regexp.MustCompile("^(?:[^(`]*(?:&&|;)\\s*)?\\s*(?:git\\s+(?:-C\\s+\\S+\\s+)?commit|gh\\s+(?:pr|issue|api)|glab\\s+(?:mr|issue|api))\\s[^|;]*$")
	// What may run a file written before.
	runsFile = regexp.MustCompile("(?:^|[\\s;&|(/\"'])(?:(?:ba|z|da|k)?sh|source|\\.|node|python3?|chmod|xargs|eval)\\s|(?:^|[;&|(\\n])\\s*\\.{0,2}/\\S")
)

// withoutTexts is cmd with the heredocs painted over that only write a file or a message, byte for byte. A script that the same line may
// run stays.
func withoutTexts(cmd string) string {
	b := []byte(cmd)
	for _, s := range dataSpans(cmd) {
		line := cmd[strings.LastIndexByte(cmd[:s[0]-1], '\n')+1 : s[0]-1]
		if !saysText.MatchString(line) && !(writesText.MatchString(line) && !runsFile.MatchString(cmd[s[1]:])) {
			continue
		}
		for i := s[0]; i < s[1]; i++ {
			if b[i] != '\n' {
				b[i] = 'x'
			}
		}
	}
	return string(b)
}

// callEnd: where the command that is on at this place ends. A separator in its quotes ends nothing, nor does a continued line.
func callEnd(cmd string, at int) int {
	quote, around := byte(0), byte(0) // around: the quote the command itself stands in, as in bash -c "jest"
	for i := 0; i < len(cmd); i++ {
		if i <= at {
			around = quote
		}
		c := cmd[i]
		switch {
		case c == '\\' && quote != '\'':
			i++
		case quote != 0 && c == quote:
			if i >= at && quote == around {
				if i+1 == len(cmd) || strings.IndexByte(" \t\n;|&)\"'", cmd[i+1]) >= 0 {
					return i
				}
				around = 0 // the word goes on: 'jest -t 'a b' -i'
			}
			quote = 0
		case quote == 0 && (c == '\'' || c == '"'):
			quote = c
		case i >= at && quote == around && (c == ';' || c == '|' || c == '\n' || strings.HasPrefix(cmd[i:], "&&")):
			return i
		}
	}
	return len(cmd)
}

// capJest gives the jest calls of cmd a worker flag. code is cmd with its texts painted over: the calls are looked for there.
func capJest(cmd, code string) string {
	var out strings.Builder
	data, last := dataSpans(code), 0
	for _, m := range jestCall.FindAllStringSubmatchIndex(code, -1) {
		end := m[1]
		if m[2] >= 0 { // behind a runner the file may be named: node node_modules/jest/bin/jest.js
			end += len(jsSuffix.FindString(code[end:]))
		}
		if after := code[end:]; after != "" && !strings.ContainsRune(" \t\n\r\f\v\\", rune(after[0])) { // "vitest|jest" in a grep is no call
			continue
		}
		rest := strings.ReplaceAll(code[end:callEnd(code, end)], "\\\n", " ")
		// In heredoc text only a call behind a runner counts, a script there may run it; a bare "jest" is code of a test.
		if m[2] < 0 && within(data, m[1]-len("jest")) {
			continue
		}
		if !workers.MatchString(rest) {
			out.WriteString(cmd[last:end] + " --maxWorkers=4")
			last = end
		}
	}
	return out.String() + cmd[last:]
}

// judge: what the hook does with a command: refuse it for good, let it wait for a place, or change it.
func judge(cmd string) (never, waits bool, changed string) {
	runs := withoutMessages(cmd) // the refusal reads the whole command, patterns of searches too
	data := dataSpans(runs)
	if slices.ContainsFunc(nodeEval.FindAllStringIndex(runs, -1), func(m []int) bool { return !within(data, m[0]) }) {
		return true, false, cmd
	}
	runs = withoutMessages(withoutPatterns(withoutTexts(cmd)))
	build := heavyBuild(runs)
	if !build && !callsSuite(runs) {
		return false, false, cmd
	}
	return false, build || heavySuite(runs), capJest(cmd, runs)
}

// ---- the kind of a command

var (
	install     = regexp.MustCompile(`\b(?:pnpm|npm|yarn)\s+(?:i|ci|install)\b[^;|&\n]*`)
	checkSh     = regexp.MustCompile(`\bcheck\.sh\b`)
	browserTest = regexp.MustCompile(`\bplaywright\b.*\btest\b`)
	wholeStart  = regexp.MustCompile(`\bplaywright\s+test`)
	wholeEnd    = regexp.MustCompile(`^\s*(?:$|[|;&)\n])`)
	wholeOption = regexp.MustCompile(`^\s+(?:-c|-j|--(?:config|project|reporter|workers|retries|repeat-each|shard|timeout|output))(?:=|\s+)[^\s|;&)]+` +
		`|^\s+-[^\s|;&)]+|^\s+\d?>+\s*&?[^\s|;&)]+`)
	grepOption = regexp.MustCompile(`^\s+-(?:g|-grep)\b`)
	unitTool   = regexp.MustCompile(`\b(?:vitest|jest|node\s+--test|go\s+test)\b`)
	unitScript = regexp.MustCompile(`\b(?:pnpm|npm|yarn)\s+(?:(?:run|-\S+(?:\s+[^-\s]\S*)?)\s+)*([\w:-]*test[\w:-]*)`)
	buildWord  = regexp.MustCompile(`build|compile`)
	intTest    = regexp.MustCompile(`--project[= ]int\b|\.int\.|integration`)
	typesTool  = regexp.MustCompile(`\btsc\b|type-?check`)
	buildTool  = regexp.MustCompile(`\b(?:build|compile)\b`)
)

func kindOf(cmd string) string {
	if rest := install.ReplaceAllString(cmd, ""); rest != cmd { // an install is the small part of a line that also tests, checks types or builds
		if kind := kindOf(rest); kind != "other" {
			return kind
		}
		return "install"
	}
	isUnit := func(m []string) bool { // "test:build" builds
		return !buildWord.MatchString(m[1][strings.LastIndex(m[1], "test"):])
	}
	switch {
	case checkSh.MatchString(cmd):
		return "check"
	case browserTest.MatchString(cmd):
		if wholeSuite(cmd) {
			return "browser-all"
		}
		return "browser"
	case unitTool.MatchString(cmd) || slices.ContainsFunc(unitScript.FindAllStringSubmatch(cmd, -1), isUnit):
		if intTest.MatchString(cmd) {
			return "int"
		}
		return "unit"
	case typesTool.MatchString(cmd):
		return "typecheck"
	case buildTool.MatchString(cmd):
		return "build"
	}
	return "other"
}

// wholeSuite: playwright with options only, no file and no -g.
func wholeSuite(cmd string) bool {
	for _, m := range wholeStart.FindAllStringIndex(cmd, -1) {
		for rest := cmd[m[1]:]; ; {
			if wholeEnd.MatchString(rest) {
				return true
			}
			n := wholeOption.FindStringIndex(rest)
			if n == nil || grepOption.MatchString(rest) {
				break
			}
			rest = rest[n[1]:]
		}
	}
	return false
}

// ---- the text of a command

var (
	assign    = regexp.MustCompile(`(^|\s)[A-Za-z_]\w*=` + value)
	quotes    = regexp.MustCompile(`['"\\]`)
	redirect  = regexp.MustCompile(`\s*\d*>>?\s*\S+|\s*<\s*\S+`)
	operators = regexp.MustCompile(`[;|&]+`)
	toolName  = regexp.MustCompile(`^(?:node|pnpm|npx|npm|tsc|next|cli\.js|[\w-]+\.mjs)$`)
	npmExec   = regexp.MustCompile(`\bnpm exec (?:--)?`)
	nice      = regexp.MustCompile(`\bnice (?:-n \d+ )?`)
	fullPath  = regexp.MustCompile(`(^|[\s=])/\S*/([^\s/])`)
	splitter  = regexp.MustCompile(` [;|&]+ `)
	runLine   = regexp.MustCompile(`ramqueue(?:\.py)? run (?:--alone )?-- ([^;|&\n]*?)\s*(?:\d*>+\s*)?(?:[;|&\n]|$)`)

	// What may be written down: names of tools, their plain options, paths of tests and packages. Everything else is a "…", so a secret
	// does not have to be recognized to stay out.
	shownWord = regexp.MustCompile(`^(?:(?:pnpm|npm|npx|yarn|node|exec|run|install|ci|test|build|typecheck|vitest|jest|playwright|next|tsc|go|sleep|sh` +
		`|[;|&]{1,2}|--|-[pcgr]|--(?:project|filter|noEmit|config|grep|reporter|test|if-present|frozen-lockfile|maxWorkers|workers|shard|repeat-each)` +
		`|(?:[a-z-]{2,20}/){0,3}tsconfig(?:\.[a-z]{2,12})*\.json` +
		`|(?:[a-z]{2,12}:){0,3}(?:type-?check|test|build|compile|lint)(?::(?:unit|integration|local|fast|build|compile|all)){0,3}` +
		`|unit|int|\d{1,3}|e2e|(?:apps|packages)/[a-z]{2,12}|@[a-z]{2,12}/[a-z]{2,12}` +
		`|(?:[a-z][a-z-]{0,30}/){0,8}[a-z][a-z-]{0,40}(?:\.(?:int|e2e|spec|test))*\.(?:e2e|spec|test|ts|tsx|mjs|js|py)))$`)
)

// plain is the same text for the same command, typed by a session or read from the process list. In memory only: it may hold a secret.
func plain(cmd string) string {
	cmd = quotes.ReplaceAllString(assign.ReplaceAllString(cmd, "$1"), "")
	words := strings.Fields(operators.ReplaceAllString(redirect.ReplaceAllString(cmd, ""), " $0 "))
	for i, w := range words {
		if name := w[strings.LastIndexByte(w, '/')+1:]; toolName.MatchString(name) {
			words[i] = name
		}
	}
	if len(words) > 1 && words[0] == "node" && words[1] != "--test" {
		words = words[1:]
	}
	text := npmExec.ReplaceAllStringFunc(strings.Join(words, " "), func(m string) string { // what is seen of npx
		if strings.HasSuffix(m, "--") {
			return m
		}
		return "npx "
	})
	return nice.ReplaceAllString(text, "")
}

func shown(text string) string {
	var words []string
	last := ""
	for _, w := range strings.Fields(text) {
		if !shownWord.MatchString(w) {
			w = "…"
		}
		if w != "…" || last != "…" {
			words = append(words, w)
		}
		last = w
	}
	r := []rune(strings.Join(words, " "))
	return string(r[:min(len(r), 400)])
}

func sum(text string) uint32 {
	return crc32.ChecksumIEEE([]byte(strings.ReplaceAll(text, " --maxWorkers=4", ""))) // what capJest adds: the hook sees the line before it
}

// textSum is the same number for the same command in every worktree and session, from its plain text: of a full path only the name counts.
func textSum(text string) uint32 { return sum(fullPath.ReplaceAllString(text, "$1$2")) }

// lineSum is the same number for the same line, so that it can be known again without being written down.
func lineSum(cmd string) uint32 { return sum(plain(cmd)) }

// linesIn: the sums of the commands that this line hands to "ramqueue run".
func linesIn(cmd string) []uint32 {
	var sums []uint32
	for _, m := range runLine.FindAllStringSubmatch(byOurName(cmd), -1) {
		sums = append(sums, lineSum(m[1]))
	}
	return sums
}
