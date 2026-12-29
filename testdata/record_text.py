#!/usr/bin/env python3
"""Writes testdata/commands.json.gz: what rules.py and ramqueue.py say about a command line, for the Go version to say the same.
The commands are those of the tests, and lines put together from pieces. Run: python3 testdata/record_text.py [file with one JSON string a
line, its answers go to stdout]"""
import gzip, json, os, random, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import ramqueue as h
import rules

HEADS = ["", "", "", "", "cd /x && ", "cd 'a b'; ", "A=1 ", "A='x y' B=2 ", "nohup ", "nice -n 15 ", "timeout 600 ", "exec ", "(", "x=$(", "git status; ", "echo a | ", "FOO=$BAR/x ", "bash -c '", "ls\n", "time "]
CALLS = ["npx jest", "jest", "jest a.spec.ts", "npx jest a.spec.ts", "npx --yes jest -t 'a b'", "npx jest -w 2", "npx jest --runInBand", "jest -i", "npx jest-cli", "pnpm exec vitest run", "vitest run --project int",
         "pnpm exec vitest run a.test.ts", "npm test", "npm t", "npm tx", "npm run test:fast", "npm run test:fast:x", "npm run test:unit", "npm run api:test:integration:local", "npm run test:build", "npm run api:test:build",
         "npm run build:fast", "npm -s test", "yarn test", "yarn", "yarn install", "yarn lint", "pnpm --filter @app/web test", "pnpm -r build", "pnpm -r --if-present build", "pnpm i", "npm ci", "npm install --save-dev jest",
         "npm --prefix a run typecheck", "npm run typecheck", "npm run type-check -- --incremental", "npx tsc -p a", "tsc", "tsc --noEmit a.ts b.tsx", "tsc -b x.json", "tsc-alias", "npx tsconfig-paths x", "tsx a.ts", "./node_modules/.bin/tsc",
         "node_modules/.bin/jest", "/usr/local/bin/node /a/b/node_modules/.bin/jest --config /tmp/x.json", "next build", "npx next build", "next dev", "playwright test", "npx playwright test a.e2e.ts", "npx playwright test -g 'a b'",
         "npx playwright test --grep x", "pnpm exec playwright test -c e2e", "pnpm exec playwright test -c e2e start.e2e", "playwright test --workers 4 --headed", "playwright test --reporter=line -j 3 step", "playwright install",
         "go test ./...", "go build ./...", "/usr/local/go/bin/go test -run X ./a", "bash scripts/check.sh", "node scripts/with-db.mjs run -- pnpm exec vitest run", "node --test t.mjs", "node -e \"require('jest')\"",
         "node -e \"import('vitest/node')\"", "node --print \"require('jest-cli').run()\"", "node -e \"require('fs')\"", "grep jest package.json", "grep 'vitest|jest' x", "git commit -m \"run npm test\"", "gh pr create --body 'npx jest'",
         "git commit -m 'node -e \"require(1)\"'", "python3 x.py", "python3 /q/ramqueue.py run -- npx jest", "python3 /q/ramqueue.py run --alone -- npm run build", "cat <<EOF\nnpx jest\njest\nEOF\n", "cat <<'E' > a.sh\ntsc\nnpm test\nE\n",
         "bash <<EOF\njest\nEOF", "cat <<-EOF\n\tjest\n\tEOF\n", "cat <<<EOF", "cat <<EOF\njest", "npx \\\n jest", "sleep 5", "npm exec -- jest", "npm exec tsc -p b", "docker run x npm test", "echo s3cret --token=abc", "", "."]
TAILS = ["", "", "", "", "", " 2>&1 | tail", " > /tmp/a.log 2>&1", " &", " --maxWorkers=4", " | grep x", ")", "'", "; echo done", " && ", " < in.txt", " --silent", " -- --watch", "\n", " |& cat", " || true", " /a/b/c=/d/e", " --shard 1/3"]
JOINS = [" && ", "; ", " | ", "\n", " || ", " & ", ";"]
PROCESSES = ["node /x/vitest.mjs run", "node /x/node_modules/.bin/jest --watch", "node /x/node_modules/.bin/jest -w 2", "node /x/jest-worker/build/processChild.js /jest", "node --test a.mjs", "go test ./...", "/usr/local/go/bin/go test -run X",
             "go build ./...", "vi go test", "node /x/typescript/bin/tsc -p a", "node /x/tsc", "node /x/tscx", "node /x/next/dist/bin/next build", "node /x/next/dist/bin/next dev", "node /x/playwright test", "node server.js", "node /x/jest.mjs"]


def answer(cmd):
    runs = rules.without_messages(cmd)
    heavy = bool(rules.HEAVY.search(runs) or rules.heavy_build(runs))
    never = rules.node_eval_runner(runs)
    text = h.normal(cmd)
    return {"cmd": cmd, "never": never, "waits": heavy and not never and (rules.heavy_build(runs) or rules.heavy_suite(runs)), "changed": rules.cap_jest(cmd) if heavy and not never else cmd,
            "kind": h.kind_of(cmd), "plain": text, "shown": h.shown(text), "sum": h.text_sum(text), "line": h.line_sum(cmd), "parts": re.split(r" (?:[;|&]+) ", text),
            "lines": [h.line_sum(x) for x in re.findall(r"ramqueue\.py run (?:--alone )?-- ([^;|&\n]*?)\s*(?:\d*>+\s*)?(?:[;|&\n]|$)", cmd)]}


def made_up():
    import test_ramqueue as t
    yield from t.Hook.COMMANDS
    yield from t.Hook.TYPICAL
    yield from CALLS
    r = random.Random(7)
    for _ in range(6000):
        yield r.choice(JOINS).join(r.choice(HEADS) + r.choice(CALLS) + r.choice(TAILS) for _ in range(r.choice([1, 1, 1, 2, 2, 3])))


if len(sys.argv) > 1:
    for line in open(sys.argv[1]):
        print(json.dumps(answer(json.loads(line))))
    sys.exit()
rows = [answer(c) for c in dict.fromkeys(made_up())]
rows += [{"process": args, "holds": rules.holds_slot(args.split()[0].split("/")[-1], args, 5, 50)} for args in PROCESSES]
with open(os.path.join(HERE, "commands.json.gz"), "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as f:
    f.write("\n".join(json.dumps(x) for x in rows).encode())
print(len(rows), "commands,", sum(x.get("waits", False) for x in rows), "wait,", sum(x.get("never", False) for x in rows), "never")
