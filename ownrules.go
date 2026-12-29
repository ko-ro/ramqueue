package main

// Rules of one's own, without building: the file "rules" in the state folder, one a line, a word and a pattern (Go regexp):
//
//	message  python3 \S*/chat\.py\s     a command that only talks about a run and starts none
//	heavy    node \S*/browser-tour\.mjs  waits for a place like a build
//	light    dist-test/\S+\.js           a test command with this in it does not wait
//	process  browser-tour\.mjs           a node process with this in its line is a heavy run
//	runner   python3 \S*/queue\.py       another name for "ramqueue"
//
// Empty lines and lines with # are passed over.

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
)

var ownRules = sync.OnceValue(func() map[string][]*regexp.Regexp {
	b, _ := os.ReadFile(filepath.Join(dir, "rules"))
	return parseRules(string(b))
})

func parseRules(text string) map[string][]*regexp.Regexp {
	rules := map[string][]*regexp.Regexp{}
	for _, line := range strings.Split(text, "\n") {
		word, pattern, _ := strings.Cut(strings.TrimSpace(line), " ")
		pattern = strings.TrimSpace(pattern)
		if word == "" || strings.HasPrefix(word, "#") {
			continue
		}
		switch word {
		case "message", "runner":
			pattern = `^\s*(?:` + pattern + ")"
		case "heavy", "light", "process":
		default:
			say("rules: %q is no kind of rule", word)
			continue
		}
		re, err := regexp.Compile(pattern)
		if err != nil || pattern == "" {
			say("rules: %q is no pattern (%v)", pattern, err)
			continue
		}
		rules[word] = append(rules[word], re)
	}
	return rules
}

func own(word, text string) bool {
	for _, re := range ownRules()[word] {
		if re.MatchString(text) {
			return true
		}
	}
	return false
}

// byOurName writes "ramqueue" in each command of the line that calls it by another name.
func byOurName(cmd string) string {
	if len(ownRules()["runner"]) == 0 {
		return cmd
	}
	var out strings.Builder
	for from := 0; from <= len(cmd); {
		end, next := len(cmd), len(cmd)+1
		if m := cmdEnd.FindStringIndex(cmd[from:]); m != nil {
			end, next = from+m[0], from+m[1]
		}
		part := cmd[from:end]
		for _, re := range ownRules()["runner"] {
			if m := re.FindStringIndex(part); m != nil {
				part = "ramqueue" + part[m[1]:]
				break
			}
		}
		out.WriteString(part)
		if next <= len(cmd) {
			out.WriteString(cmd[end:next])
		}
		from = next
	}
	return out.String()
}
