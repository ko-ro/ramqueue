# ramqueue

Many Claude Code sessions on one Mac start test suites, builds and type checks at the same moment. Memory runs out, the Mac swaps and dies.

ramqueue is a hook in front of those commands. A heavy one starts when its memory is really free, otherwise it waits in a line. With it comes a dashboard for the moment when the Mac gets hot and you want to know why.

![The dashboard with invented runs](docs/dashboard.png)

## Install

One program, no daemon, no admin rights. macOS on Apple silicon (tried on an M3 Pro). To build it: Go 1.23 or newer and the command line tools of Xcode.

```sh
go build -ldflags "-s -w" -o ramqueue .
./ramqueue on                     # ~/.claude/settings.json
./ramqueue on path/settings.json  # other settings files, any number of them
./ramqueue off                    # the way back: no new command is held in any session
```

`on` copies the program to `~/.claude/ramqueue`, tries the hook once, and only then adds it to the settings. Each settings file is copied beside itself first. `on --beside` holds nobody and only writes down what it would have said. From then on nothing is to be done: sessions type their commands as before.

## Commands

| Command | What it does |
|---|---|
| `ramqueue dash` | the dashboard, http://127.0.0.1:4747 (`/?demo` shows invented runs). It listens on this Mac only; other accounts of the same Mac can open it too |
| `ramqueue status` | who runs, who waits and why, what is free, what holds memory for nothing |
| `ramqueue mine 30` | the Mac is yours for 30 minutes: nothing heavy starts, what is on goes to its end. `ramqueue mine 0` ends it |
| `ramqueue run -- <command>` | for a big run: waits for a place; when memory gets tight it is stopped and starts again by itself (not a command of unknown kind, nor one that reads from a pipe). A server it leaves behind is ended |
| `ramqueue run --alone -- <command>` | for a measurement: nothing heavy runs beside it, for 20 minutes at most |

## What is heavy

[rules.go](rules.go) says it, in a few patterns at its top. Known so far: jest, vitest, `npm/pnpm/yarn test`, `go test`, installs, `tsc` and builds of a whole project, playwright. A jest or vitest run of named test files, `tsc a.ts` and scripts whose name ends in `:fast` do not wait.

Two more things it does: a `jest` call without a worker flag gets `--maxWorkers=4`, and jest or vitest inside `node -e` is refused, because every worker would start the whole run again.

Rules of your own need no build: one a line in `~/.claude/ramqueue/rules`, see the top of [ownrules.go](ownrules.go).

## How it decides

- **Who waits or runs does the work.** Every 2 seconds each of them looks at the Mac and changes one state file under one lock. It asks macOS directly, so one look costs about 9 ms of processor time: less than half a percent of a core.
- **The first two runs go** whatever the estimates say, while macOS reports normal memory pressure and swap does not grow. Never more than six.
- **From the third on, memory over time decides.** Each command is known by the memory curve of its last runs. What counts is what the running ones hold now and what their curves still add. 2 GB and one core stay for you while you are at the Mac, 1 GB when you are away.
- **One line, by time.** A short run stands as if it had asked 30 minutes earlier, a release 10. Whoever does not fit may be passed, but only for its first 10 minutes, so nobody waits for ever. A project with nothing running goes before one that has a run on.
- **When memory gets tight,** a run started by `ramqueue run` may be stopped, keeps its place and starts again; twice at most. Runs that came through the hook are never stopped.
- **On battery:** below 30% one heavy run at a time, below 10% none.
- **The hook waits nine minutes,** then refuses with the reason. The place in the line is kept for 15 minutes more.
- **When the queue itself fails,** a simple limit of two runs takes over.

What it writes down stays in `~/.claude/ramqueue`, readable by you only: the folder and project of each run, and of its command the names of tools, plain options and test paths. Every other word becomes "…", so a secret in it is not written. A checksum of the command stands beside it, to know it again.

The numbers are constants at the top of [decide.go](decide.go).

## Tests

`go test .`: half a minute, with real processes (needs node and git) and a state folder of its own.

The first version was written in Python; it is on the branch [`first-version`](../../tree/first-version). `testdata/` keeps its recorded answers, and the Go tests compare every decision with them. Where the two differ on purpose, the test says so.
