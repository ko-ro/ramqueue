# ramqueue

**A queue for heavy commands, for people who run many Claude Code sessions on one Mac.**

Five sessions start five test suites at the same moment. Memory runs out, the Mac swaps, and everything stands still, you included. ramqueue sits in front of those commands: a heavy one starts when there is really memory for it, otherwise it waits its turn. Your sessions work as before and need not know about it.

![The dashboard, with invented runs](docs/dashboard.png)

- **Nothing to change.** It is a hook of Claude Code. `npm test`, `tsc`, a build: Claude types them as always.
- **It learns.** After a few runs it knows how much memory each command takes, and when.
- **Light commands do not wait.** The hook answers `ls` in about 6 ms.
- **No daemon, no admin rights, no network.** One program, one folder.

## Quick start

Tell Claude Code:

> Install https://github.com/ko-ro/ramqueue on this Mac, follow its README.

Or do it yourself:

```sh
git clone https://github.com/ko-ro/ramqueue && cd ramqueue
go build -ldflags "-s -w" -o ramqueue .
./ramqueue on      # adds the hook to ~/.claude/settings.json, after a copy of that file
./ramqueue status  # it answers: done
./ramqueue dash    # the dashboard: http://127.0.0.1:4747
```

It needs a Mac with Apple silicon and two things for the build:

| Missing | Get it |
|---|---|
| Go 1.23 or newer | `brew install go` |
| a C compiler (`clang`) | `xcode-select --install`. These are only the small command line tools, not the Xcode app; whoever has Homebrew has them already |

After `on` the cloned folder can go: the program has its own copy in `~/.claude/ramqueue`.

- **Not sure yet?** `./ramqueue on --beside` holds nobody and only writes down what it would have done.
- **Other settings files?** Name them: `./ramqueue on path/to/settings.json`.
- **Claude may not change its own settings?** Then type `! ./ramqueue on` in the session yourself.
- **Out again:** `~/.claude/ramqueue/ramqueue off`.

## What you will see

Most of the time nothing. When a command has to wait, the session simply takes longer. `~/.claude/ramqueue/ramqueue status` says why:

```
free: 9.4 GB, 3.5 of 12 cores; pressure 1, swap 0.4 GB; kept for the person (at the Mac): 2 GB, 1 cores; mode on
running  normal    4.1 min  6.7 of 8.5 GB  3.4 cores  unit of shop: npx vitest run
running  normal    0.7 min  1.2 of 1.4 GB  0.9 cores  build of docs: npm run build
waiting  normal    1.2 min  unit of payments: needs 9.0 GB, 5.9 free
```

After nine minutes the hook gives up and tells Claude the reason, so that it can come back later or run only the tests it needs. Its place in the line is kept for another 15 minutes.

## Commands

`on` puts the program into `~/.claude/ramqueue`. Call it from there, or put that folder on your `PATH`.

| Command | What it does |
|---|---|
| `ramqueue dash [port]` | the dashboard: processor, memory, heat, who runs and who waits. `/?demo` shows it with invented runs |
| `ramqueue status` | the same in the terminal, and what holds memory for nothing |
| `ramqueue mine 30` | the Mac is yours for 30 minutes: nothing heavy starts, what is on finishes. `mine 0` ends it |
| `ramqueue run -- <command>` | for a long run: waits as long as it takes. When memory gets tight, it may be stopped and started again by itself |
| `ramqueue run --alone -- <command>` | for a measurement: nothing heavy starts beside it for its first 10 minutes. Not for ordinary tests: everybody else waits meanwhile |
| `ramqueue on`, `ramqueue off` | the hook in, the hook out |

## What counts as heavy

| Waits | Does not wait |
|---|---|
| whole suites: jest, vitest, `npm`/`pnpm`/`yarn test`, `go test`, playwright | jest or vitest with named test files |
| `tsc` for a whole project, builds | `tsc a.ts`, scripts whose name ends in `:fast` |
| `npm`/`pnpm`/`yarn install` | everything else |

Two habits of jest are handled as well. A call without a worker flag gets `--maxWorkers=4`. And jest or vitest inside `node -e` is refused: every worker would start the whole run again.

Your own rules go into `~/.claude/ramqueue/rules`, one a line, with no build:

```
heavy    node \S*/browser-tour\.mjs
light    dist-test/\S+\.js
```

All the words it knows are at the top of [ownrules.go](ownrules.go).

## How it decides

1. **Two runs always go,** as long as macOS reports normal memory pressure and swap does not grow. There are never more than six.
2. **From the third on, memory decides:** what the running ones hold now, plus what they will still take by the curves of their last runs.
3. **Some of the Mac stays yours:** 2 GB and one core while you are at it, 1 GB when you are away.
4. **The line is fair.** It goes by time, with a head start for short runs and releases. A small run may pass a big one that does not fit, but only for ten minutes.
5. **When memory gets tight,** only runs started with `ramqueue run` may be stopped, twice at most. Those that came through the hook never are.
6. **On battery** below 30% one heavy run goes at a time, below 20% none starts.

If the queue itself fails, a simple limit of two runs takes over. The numbers are constants at the top of [decide.go](decide.go).

There is no process in the background that rules it all. Whoever waits or runs looks at the Mac every two seconds and changes one state file under a lock. That costs less than half a percent of a core.

## Privacy

Nothing leaves your Mac. In `~/.claude/ramqueue`, readable by you only, it keeps the folder and project of each run, its memory and time, and its command with only tool names, plain options and test paths left in. Every other word becomes "…", so a token in a command is not written down.

The dashboard listens on this Mac only. It has no password, so other accounts of the same Mac can open it.

## Limits

- Only macOS on Apple silicon, tried on one Mac (M3 Pro, 36 GB).
- It knows JavaScript, TypeScript and Go tools. For others write a rule.
- The first runs of a new command are guesses. An unknown one may be given more memory than it needs, and then others wait longer than they should.

## Development

`go test .` takes half a minute. It starts real processes in a state folder of its own and needs node and git.

The first version was written in Python and is on the branch [`first-version`](../../tree/first-version). Its recorded answers are in `testdata/`, and the Go version is checked against them.

## License

[MIT](LICENSE)
