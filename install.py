#!/usr/bin/env python3
"""Puts ramqueue in front of the heavy commands of Claude Code, or takes it out again.

usage: python3 install.py on|off [settings.json ...]      default: ~/.claude/settings.json

on:  copies ramqueue.py and rules.py to ~/.claude/ramqueue, tries the hook once, then adds it to each settings file.
     Type it again after a change of the code or the rules.
off: takes ramqueue.py away, from then on no new command is held in any session, and removes the hook from each settings
     file. The rules and what the queue has learned stay in ~/.claude/ramqueue.
A settings file is copied beside itself before it is changed."""
import json, os, re, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~/.claude/ramqueue")
# Without the copy nobody is held; when it fails, rules.py answers with its simple limit.
LINE = ('d="$HOME/.claude/ramqueue"; [ -f "$d/ramqueue.py" ] || exit 0; i=$(cat); '
        'printf %s "$i" | python3 "$d/ramqueue.py" hook || printf %s "$i" | python3 "$d/rules.py"')
DEFAULT = os.path.expanduser("~/.claude/settings.json")
HOOK = {"matcher": "Bash", "hooks": [{"type": "command", "command": LINE, "timeout": 600}]}


def changed(settings, on):
    """The settings with our hook in them once, or not at all; everything else as it was."""
    new = json.loads(json.dumps(settings))
    hooks = new.setdefault("hooks", {})
    groups = []
    for g in hooks.get("PreToolUse", []):
        keep = [h for h in g.get("hooks", []) if not re.search(r"\.claude/ramqueue.*ramqueue\.py", h.get("command", ""))]
        if keep or not g.get("hooks"):  # a group that held only our hook goes
            groups.append({**g, "hooks": keep} if "hooks" in g else g)
    hooks["PreToolUse"] = groups + ([HOOK] if on else [])
    if not hooks["PreToolUse"]:
        del hooks["PreToolUse"]
    if not hooks:
        del new["hooks"]
    return new


def plan(files, on):
    """[(path, new settings)] of the files to change. All are read before the first is written."""
    todo = []
    for path in dict.fromkeys(map(os.path.realpath, files or [DEFAULT])):  # a link stays a link
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
        except FileNotFoundError:
            if files:
                sys.exit(f"{path} is not there: no settings changed")
            old = {}
        except ValueError as err:
            sys.exit(f"{path} is not valid JSON ({err}): no settings changed")
        if changed(old, on) != old:
            todo.append((path, changed(old, on)))
    return todo


def write(path, data):
    with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(data)
    if os.path.exists(path):
        shutil.copymode(path, path + ".tmp")
    os.replace(path + ".tmp", path)


def save(todo):
    for path, new in todo:
        if os.path.exists(path):
            shutil.copy2(path, path + time.strftime(".before-ramqueue-%Y%m%d-%H%M%S"))
        write(path, json.dumps(new, ensure_ascii=False, indent=2) + "\n")
        print("changed:", path)


def works():
    """A command that is never allowed must be refused, a light one must pass."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("RAMQUEUE_")}
    say = lambda cmd: subprocess.run(["sh", "-c", LINE], input=json.dumps({"tool_input": {"command": cmd}, "cwd": "/"}), env=env, capture_output=True, text=True, timeout=120)
    try:
        bad, light = say("node -e \"require('jest')\""), say("ls")
    except subprocess.TimeoutExpired:
        return False
    return '"deny"' in bad.stdout and not bad.stderr and (light.returncode, light.stdout, light.stderr) == (0, "", "")


def main(a):
    if sys.version_info < (3, 9):
        sys.exit("needs Python 3.9 or newer")
    if a[:1] not in (["on"], ["off"]):
        sys.exit(__doc__)
    on, tool = a[0] == "on", os.path.join(HOME, "ramqueue.py")
    if not on:
        if os.path.exists(tool):  # first: from here on nobody is held, whatever is wrong with a settings file
            os.remove(tool)
        save(plan(a[1:], on))
        return print("ramqueue is off")
    todo = plan(a[1:], on)
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    new = {"mode": "on\n"}
    for name in ("rules.py", "ramqueue.py"):
        with open(os.path.join(HERE, name), encoding="utf-8") as f:
            new[name] = f.read()
    before = {}
    for name in new:
        path = os.path.join(HOME, name)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                before[name] = f.read()
    if before.get("rules.py", new["rules.py"]) != new["rules.py"]:
        write(os.path.join(HOME, "rules.py.before"), before["rules.py"])
        print("the installed rules were different, they are kept as", os.path.join(HOME, "rules.py.before"))
    for name, text in new.items():
        write(os.path.join(HOME, name), text)
    if not works():
        for name in new:
            path = os.path.join(HOME, name)
            write(path, before[name]) if name in before else os.remove(path)
        sys.exit("the hook does not answer as it should: everything is back as it was, no settings changed")
    save(todo)
    print(f"ramqueue is on; back: python3 {os.path.join(HERE, 'install.py')} off")


if __name__ == "__main__":
    main(sys.argv[1:])
