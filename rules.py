#!/usr/bin/env python3
"""What is heavy. ramqueue.py asks this file about every command a Claude Code session types; change it to fit your tools.

- Heavy: a whole test suite (jest, vitest, npm/pnpm/yarn test, go test), an install, a build or type check of a whole project, a
  playwright run. It waits for a place.
- Light: a jest or vitest run aimed at named test files, "tsc a.ts b.ts", a script whose name ends in ":fast". It does not wait.
- A jest call without a worker flag gets --maxWorkers=4, also a light one.
- Never allowed: jest or vitest loaded inside "node -e". Each forked worker inherits -e and starts a whole new run, a fork bomb.

It also works as a hook by itself, with a simple limit of MAX_HEAVY runs: that is what answers when the queue fails.
"""
import json, os, re, subprocess, sys, time

MAX_HEAVY = 2
WAIT_S = 540          # the timeout of the hook in settings.json must stay above this
POLL_S = 10
STALE_S = 20 * 60     # a run older than this whose whole process tree sits idle hangs and does not count

# Where a command can start: at the beginning of a line or of a part of it (VAR=x may stand before it), or behind a runner.
RUNNER = r"\b(?:npx(?:\s+-\S+)*|pnpm|yarn|exec|timeout\s+\d+)\s+|node_modules/\.bin/"
START = r"(?:(?:^|[;&|(\n])\s*(?:[A-Za-z_]\w*=\S*\s+)*|" + RUNNER + ")"
# npm, pnpm or yarn with their options, up to the name of the script
PM = r"(?:npm|pnpm|yarn)\s+(?:(?:run|(?:--filter|-F|--prefix|--dir|-C|--workspace|-w)\s+\S+|-\S+)\s+)*"
NOT_FAST = r"(?![\w:-]*:fast(?![\w:-]))"

# Only real calls, so "grep jest package.json" is not held back.
HEAVY = re.compile(
    START + r"(?:jest|vitest)\b"
    r"|\b" + PM + NOT_FAST + r"(?:t(?=\s|$)|test\b|[\w:-]*test:(?:unit|integration)[\w:-]*\b)"
    r"|" + START + PM + r"(?:ci|i|install)(?=[\s;&|)]|$)|" + START + r"yarn\s*(?=$|[;&|\n])"
    r"|\b(?:npm ci|pnpm install|yarn install|go test)\b"
)
# Aimed at named files: seconds, a few workers.
TARGETED = re.compile(r"\.(spec|test)\.[cm]?[jt]s\b|--runTestsByPath|(?<!\S)-t\s|--testNamePattern")
BUILD = re.compile(
    r"\b" + PM + NOT_FAST + r"[\w:-]*(?:build|typecheck|type-check)[\w:-]*\b"
    r"|" + START + r"next\s+build\b|\bplaywright\s+test\b"
)
# A tsc call (not tsconfig, not tsc-alias); its arguments run to the end of the command.
TSC_CALL = re.compile(START + r"tsc(?![\w.-])([^;&|\n]*)")
TS_FILE_ARG = re.compile(r"(?<!\S)(?!-)\S+\.[cm]?tsx?(?=\s|$)")

# Heavy processes as ps shows them: the node at the root of a run, not the workers of jest.
RUNNING = re.compile(
    r"/(jest|vitest)(\.m?js)?(\s|$)|jest(-cli)?/bin/jest|vitest\.mjs|\snode --test|\bnpm (ci|install)\b"
    r"|/tsc(\s|$)|typescript/bin/tsc\b|next/dist/bin/next build|/next build\b|playwright test"
)
GO = re.compile(r"(?:\S*/)?go test\b")

NODE_EVAL_RUNNER = re.compile(
    r"\bnode\b[^\n;&|]*?\s(?:-e|-p|--eval|--print)\b[^\n]*?"
    r"(?:require|import)\s*\(\s*['\"](?:jest-cli|jest|@jest/core|vitest)(?:/[^'\"]*)?['\"]"
)

# A jest call: behind a runner (tool), or bare at the start of a command. Followed by a space: "vitest|jest" in a grep is no call.
JEST_CALL = re.compile(r"(?:(?P<tool>" + RUNNER + r")|(?:^|[;&|(\n])[ \t]*)jest(?=\s|$)")
WORKER_FLAG = re.compile(r"--maxWorkers|(?<!\S)-w\s|--runInBand|(?<!\S)-i(\s|$)")
SEGMENT_END = re.compile(r";|&&|\|\|?|\n")  # the end of one command; 2>&1 is none
HEREDOC = re.compile(r"(?<!<)<<(-?)[ \t]*(['\"]?)([A-Za-z_][\w.-]*)\2")
SHELL_BEFORE = re.compile(r"(?:^|[\s;&|(/])(?:ba|z|da|k)?sh(?:\s+-\w+)*\s*$")  # a shell reads the heredoc as commands

# Commands that only talk about a heavy run and start none themselves.
MESSAGE = re.compile(r"\s*(?:git\s+commit|gh\s+(?:pr|issue|api)|glab\s+(?:mr|issue|api))\s")


def data_spans(cmd):
    """Heredoc bodies fed to anything but a shell: text, not commands. Only a heredoc whose end line is found counts, and only
    the first one on a line. Anything unsure stays code, so a real jest call is still capped."""
    spans, seen_lines = [], set()
    for m in HEREDOC.finditer(cmd):
        if any(a <= m.start() < b for a, b in spans):
            continue
        line_start = cmd.rfind("\n", 0, m.start()) + 1
        if line_start in seen_lines:
            continue
        seen_lines.add(line_start)
        body = cmd.find("\n", m.end())
        if body < 0:
            continue
        end = re.compile(r"^" + ("\t*" if m.group(1) else "") + re.escape(m.group(3)) + r"$", re.M).search(cmd, body + 1)
        if not end or SHELL_BEFORE.search(cmd[line_start:m.start()]):
            continue
        spans.append((body + 1, end.start()))
    return spans


def outside(cmd):
    """Tells whether a match in cmd lies outside such text."""
    spans = data_spans(cmd)
    return lambda at: not any(a <= at < b for a, b in spans)


def node_eval_runner(cmd):
    # ponytail: a python script inside a heredoc that starts node -e with jest slips through; add when seen
    is_code = outside(cmd)
    return any(is_code(m.start()) for m in NODE_EVAL_RUNNER.finditer(cmd))


def heavy_build(cmd):
    """A tsc of a whole project, a build or a browser run."""
    is_code = outside(cmd)
    return any(is_code(m.start()) for m in BUILD.finditer(cmd)) or \
        any(is_code(m.start()) and not TS_FILE_ARG.search(m.group(1)) for m in TSC_CALL.finditer(cmd))


def without_messages(cmd):
    """cmd with its message calls cut out: what is left is what can run. Anything unsure (heredoc, "$(", a backtick or an open
    quote in the command) leaves cmd whole, so a real heavy run is still held."""
    if any(x in cmd for x in ("<<", "$(", "\x60", "<(", ">(")):
        return cmd
    parts, cur, q, i = [], "", None, 0
    while i < len(cmd):
        c = cmd[i]
        if c == "\\" and q != "'" and i + 1 < len(cmd):
            cur += cmd[i:i + 2]
            i += 2
            continue
        if q:
            q = None if c == q else q
        elif c in "'\"":
            q = c
        elif c in ";|\n" or (c == "&" and cmd[i - 1:i] not in ("<", ">")):  # "2>&1" ends nothing
            parts += [cur, c]
            cur, i = "", i + 1
            continue
        cur += c
        i += 1
    if q:
        return cmd
    return "".join("" if MESSAGE.match(x) else x for x in parts + [cur])


def heavy_suite(cmd):
    """A whole test suite or an install. Each command of the line for itself: a test file named in one does not make another light."""
    return any(HEAVY.search(part) and not TARGETED.search(part) for part in SEGMENT_END.split(cmd.replace("\\\n", " ")))


def cap_jest(cmd):
    is_code, out, last = outside(cmd), [], 0
    for m in JEST_CALL.finditer(cmd):
        at = m.end() - len("jest")  # the match may start at the newline before
        # In heredoc text only a call behind a runner counts, a script there may run it; a bare "jest" is code of a test.
        if not m.group("tool") and not is_code(at):
            continue
        rest = cmd[m.end():]
        stop = SEGMENT_END.search(rest)
        if WORKER_FLAG.search(rest[: stop.start()] if stop else rest):
            continue
        out.append(cmd[last:m.end()] + " --maxWorkers=4")
        last = m.end()
    return "".join(out) + cmd[last:]


def age_s(etime):
    """Seconds of what ps writes as [[dd-]hh:]mm:ss."""
    d, _, hms = etime.rpartition("-")
    parts = [int(x) for x in hms.split(":")]
    parts = [0] * (3 - len(parts)) + parts
    return (int(d) if d else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def holds_slot(comm, args, age, tree_cpu):
    """Whether this process is the root of a heavy run."""
    node = comm.endswith("node") or args.split(" ", 1)[0].endswith("/node")  # ps cuts a full path to 16 letters in comm
    if not (GO.match(args) or node and RUNNING.search(" " + args) and "jest-worker" not in args):
        return False
    if re.search(r"(?<!\S)(--watch|-w)(?!\S)", args):
        return False  # a watcher never ends
    return not (age > STALE_S and tree_cpu < 1)


def heavy_running():
    """How many heavy runs are on. ramqueue.py puts a count of its own in place of this one."""
    out = subprocess.run(["ps", "-Ao", "pid=,ppid=,etime=,%cpu=,comm=,args="], capture_output=True, encoding="utf-8", errors="replace",
                         env={**os.environ, "LC_ALL": "en_US.UTF-8"}).stdout
    procs, kids = {}, {}
    for line in out.splitlines():
        f = line.split(None, 4)
        if len(f) == 5:
            procs[f[0]] = (f[1], f[2], float(f[3].replace(",", ".")), f[4])
            kids.setdefault(f[1], []).append(f[0])

    def tree_cpu(pid):
        return procs[pid][2] + sum(tree_cpu(k) for k in kids.get(pid, []) if k != pid)

    runs = set()
    for pid, (_, etime, _, rest) in procs.items():
        comm, _, args = rest.partition(" ")
        if holds_slot(comm, args.strip(), age_s(etime), tree_cpu(pid)):
            runs.add(pid)

    def inside_a_run(pid):  # a wrapper and what it starts are one run, not two
        up = procs[pid][0]
        while up in procs and up != procs[up][0]:
            if up in runs:
                return True
            up = procs[up][0]
        return False

    return sum(not inside_a_run(pid) for pid in runs)


def pressure():
    """Memory pressure as macOS sees it: 1 normal, 2 warning, 4 critical."""
    try:
        return int(subprocess.run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], capture_output=True, text=True).stdout.strip() or 1)
    except ValueError:
        return 1


def slot_free():
    """The simple limit. ramqueue.py puts the answer of the queue in place of this one."""
    n, p = heavy_running(), pressure()
    if p >= 4:
        return False, f"macOS memory pressure is critical; {n} heavy run(s) active"
    if p >= 2 and n > 0:
        return False, f"memory pressure warning and {n} heavy run(s) already active"
    if n >= MAX_HEAVY:
        return False, f"{n} heavy runs already active on this Mac (limit {MAX_HEAVY})"
    return True, ""


def main():
    data = json.load(sys.stdin)
    tool_input = data.get("tool_input") or {}
    cmd = tool_input.get("command", "")
    runs = without_messages(cmd)
    if node_eval_runner(runs):
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "Never load jest or vitest inside node -e/-p: each forked worker inherits -e and starts a new full run (a fork "
                "bomb), and the test file after -- is lost. Run \x60npx jest --maxWorkers=4 <file>\x60 instead."
            ),
        }}))
        return
    if not HEAVY.search(runs) and not heavy_build(runs):
        return
    out = {"hookEventName": "PreToolUse"}
    new_cmd = cap_jest(cmd)
    if new_cmd != cmd:
        out["updatedInput"] = {**tool_input, "command": new_cmd}
    if heavy_build(runs) or heavy_suite(runs):
        deadline = time.time() + WAIT_S
        ok, why = slot_free()
        while not ok and time.time() < deadline:
            time.sleep(POLL_S)
            ok, why = slot_free()
        if not ok:
            out["permissionDecision"] = "deny"
            out["permissionDecisionReason"] = (
                f"Heavy run held back: {why}. Other Claude sessions are running test suites, type checks or builds. "
                "Wait a few minutes and retry, run only the test files you changed, or type-check named files "
                "(\x60tsc --noEmit a.ts b.ts\x60)."
            )
    if len(out) > 1:
        print(json.dumps({"hookSpecificOutput": out}))


if __name__ == "__main__":
    main()
