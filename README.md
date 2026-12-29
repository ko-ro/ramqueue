# ramqueue

Many Claude Code sessions on one Mac start test suites, builds and type checks at the same moment. Memory runs out, the Mac swaps and dies.

ramqueue is a hook in front of those commands. A heavy one starts when its memory is really free, otherwise it waits in a line. With it comes a dashboard for the moment when the Mac gets hot and you want to know why.

![The dashboard with invented runs](docs/dashboard.png)

## Install

macOS and Python 3.9 or newer (tested with 3.9 and 3.11 on an M3 Pro). No packages, no daemon, no admin rights.

```sh
python3 install.py on                     # ~/.claude/settings.json
python3 install.py on path/settings.json  # other settings files, any number of them
python3 install.py off                    # the way back: no new command is held in any session
```

It copies `ramqueue.py` and `rules.py` to `~/.claude/ramqueue`, tries the hook once, and only then adds it to the settings. Each settings file is copied beside itself first. From then on nothing is to be done: sessions type their commands as before.

The dashboard: `python3 dash.py`, then http://127.0.0.1:4747 (`/?demo` shows invented runs). It listens on this Mac only.

## Commands

With `rq` for `python3 ~/.claude/ramqueue/ramqueue.py`:

| Command | What it does |
|---|---|
| `rq status` | who runs, who waits and why, what is free, what holds memory for nothing |
| `rq mine 30` | the Mac is yours for 30 minutes: nothing heavy starts, what is on goes to its end. `rq mine 0` ends it |
| `rq run -- <command>` | for a big run: waits for a place; when memory gets tight it is stopped and starts again by itself (not a command of unknown kind, nor one that reads from a pipe). A server it leaves behind is ended |
| `rq run --alone -- <command>` | for a measurement: nothing heavy runs beside it, for 20 minutes at most |
| `rq table 24` | what each kind of run took in the last 24 hours |
| `rq forget unit [folder]` | a change made these tests lighter: their old peaks count no more |

## What is heavy

[rules.py](rules.py) says it, in a few patterns at its top. Known so far: jest, vitest, `npm/pnpm/yarn test`, `go test`, installs, `tsc` and builds of a whole project, playwright. A jest or vitest run of named test files, `tsc a.ts` and scripts whose name ends in `:fast` do not wait.

Two more things it does: a `jest` call without a worker flag gets `--maxWorkers=4`, and jest or vitest inside `node -e` is refused, because every worker would start the whole run again.

Change the file and type `install.py on` again.

## How it decides

- **Who waits or runs does the work.** Every 2 seconds each of them looks at the Mac and changes one state file under one lock. One look takes about 80 ms of processor time, nearly all of it `ps`, `vm_stat` and `sysctl`.
- **The first two runs go** whatever the estimates say, while macOS reports normal memory pressure and swap does not grow. Never more than six.
- **From the third on, memory over time decides.** Each command is known by the memory curve of its last runs. What counts is what the running ones hold now and what their curves still add. 2 GB and one core stay for you while you are at the Mac, 1 GB when you are away.
- **One line, by time.** A short run stands as if it had asked 30 minutes earlier, a release 10. Whoever does not fit may be passed, but only for its first 10 minutes, so nobody waits for ever. A project with nothing running goes before one that has a run on.
- **When memory gets tight,** a run started by `rq run` may be stopped, keeps its place and starts again; twice at most. Runs that came through the hook are never stopped.
- **On battery:** below 30% one heavy run at a time, below 10% none.
- **The hook waits nine minutes,** then refuses with the reason. The place in the line is kept for 15 minutes more.
- **When the queue itself fails,** a simple limit of two runs takes over.

What it writes down stays in `~/.claude/ramqueue`, readable by you only: the folder and project of each run, and of its command the names of tools, plain options and test paths. Every other word becomes "…", so a secret in it is not written. A checksum of the command stands beside it, to know it again.

The numbers are constants at the top of [ramqueue.py](ramqueue.py).

## Tests

`python3 test_ramqueue.py`: about four minutes, with real processes (needs node and git) and a state folder of its own. One copy at a time.
