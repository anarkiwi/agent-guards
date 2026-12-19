#!/usr/bin/python3
"""PreToolUse guard denying fragile shell wait loops in a Bash command.
Flags self-matching PID polls, GitHub polling loops, sleeping loops with no deadline
and inotifywait on NFS, naming the sanctioned replacement for each. A token scanner,
not a shell interpreter: heuristic, and unparseable commands are allowed."""

import itertools
import json
import os
import re
import sys

import commits

SCRATCH = "/scratch"
SEPARATOR_CHARS = frozenset("();&|")
PREFIXES = frozenset({"!", "{", "}", "if", "then", "else", "elif", "do", "time", "fi"})
LOOPS = frozenset({"while", "until", "for"})
POLLING = frozenset({"while", "until", "cfor", "watch"})
UNBOUNDED = frozenset({"while", "until", "cfor"})
SHELLS = frozenset({"bash", "sh", "zsh"})
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z0-9_]+)\2")
COUNTER_TESTS = frozenset({"-lt", "-le", "-gt", "-ge"})
WRAPPER_VALUE_OPTS = {
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nohup": frozenset(),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "setsid": frozenset(),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-C", "-D", "-h", "-p", "-r", "-t"}),
}
WATCH_VALUE_OPTS = frozenset({"-n", "--interval"})
GH_VALUE_OPTS = frozenset({"-R", "--repo", "--hostname"})
GH_POLLED = frozenset({"pr", "run", "api"})
INOTIFY_VALUE_OPTS = frozenset(
    {
        "-e",
        "--event",
        "-t",
        "--timeout",
        "--format",
        "--timefmt",
        "--exclude",
        "--excludei",
        "--include",
        "--includei",
        "-o",
        "--outfile",
        "--fromfile",
    }
)
BOUNDED_POLL = "`timeout <seconds> bash -c 'until <cond>; do sleep 5; done'`"
PID_WAIT = "`tail --pid=$PID -f /dev/null` or `waitpid $PID`"
MESSAGES = {
    "pid": (
        "PID self-match: `pgrep -f`, `pkill -f` or `ps | grep` in a loop also matches the "
        "shell running the loop, whose command line contains the pattern, so it never ends. "
        f"Capture `PID=$!` when starting the process and wait with {PID_WAIT}, or start it "
        "with the Bash tool's run_in_background and wait for the exit notification."
    ),
    "gh": (
        "GitHub polling: `gh pr`/`gh run`/`gh api` in a polling loop, or `gh pr checks --watch`, "
        "misses merge conflicts so it can wait forever, and duplicates other watchers. Run "
        "`pr-wait <PR> [--merge]` with run_in_background instead: its exit code says merged, "
        "conflict, failed checks or blocked, and it refuses a second watcher on the same PR."
    ),
    "unbounded": (
        "Unbounded wait loop: a `while`/`until`/`for ((;;))` loop that sleeps has no deadline. "
        f"Bound it with {BOUNDED_POLL}; for a process use {PID_WAIT}; for a PR use `pr-wait <PR>`."
    ),
    "inotify": (
        f"inotifywait under {{scratch}}: it is NFS, and inotify misses changes made from "
        f"other hosts. Use a bounded poll instead: {BOUNDED_POLL}."
    ),
}


def drop_heredocs(command):
    """Return command with each heredoc body removed, since its text is data, not commands."""
    kept, pending = [], []
    for line in command.split("\n"):
        if pending:
            strip, delimiter = pending[0]
            if (line.lstrip("\t") if strip else line) == delimiter:
                pending.pop(0)
            continue
        kept.append(line)
        pending = [(bool(m.group(1)), m.group(3)) for m in HEREDOC.finditer(line)]
    return "\n".join(kept)


def counted(condition):
    """Return whether a loop condition is a numeric test, as a counter bounding the loop."""
    return any(token in COUNTER_TESTS for token in condition)


def pieces(segment):
    """Yield (words, following token) for a segment split again on punctuation runs like `);`."""
    groups = [(sep, list(group)) for sep, group in itertools.groupby(segment, key=is_separator)]
    for i, (separator, group) in enumerate(groups):
        if not separator:
            yield group, groups[i + 1][1][0] if i + 1 < len(groups) else None


def is_separator(token):
    return bool(token) and set(token) <= SEPARATOR_CHARS


def strip_prefixes(words):
    i = 0
    while i < len(words) and words[i] in PREFIXES:
        i += 1
    return words[i:]


def skip_options(args, value_opts):
    """Return the index of the first argument that is not an option or its value."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        if args[i] == "--":
            return i + 1
        name, eq, _ = args[i].partition("=")
        i += 2 if name in value_opts and not eq else 1
    return i


def unwrap(words):
    """Return (real command words, whether a `timeout` wraps it)."""
    bounded = False
    while words:
        name = os.path.basename(words[0])
        if ASSIGNMENT.match(words[0]):
            words = words[1:]
        elif name in WRAPPER_VALUE_OPTS:
            rest = words[1:]
            rest = rest[skip_options(rest, WRAPPER_VALUE_OPTS[name]) :]
            if name == "env":
                while rest and ASSIGNMENT.match(rest[0]):
                    rest = rest[1:]
            if name == "timeout":
                bounded, rest = True, rest[1:]
            words = rest
        else:
            break
    return words, bounded


def short_flag(token, char):
    return token.startswith("-") and not token.startswith("--") and char in token[1:]


def shell_script(args):
    """Return the script string of `bash -c SCRIPT`, else None."""
    for i, token in enumerate(args):
        if not token.startswith("-"):
            return None
        if short_flag(token, "c"):
            return args[i + 1] if i + 1 < len(args) else None
    return None


def inotify_paths(args):
    i = 0
    while i < len(args):
        token = args[i]
        name, eq, _ = token.partition("=")
        if token.startswith("-") and token != "-":
            i += 2 if name in INOTIFY_VALUE_OPTS and not eq else 1
            continue
        yield token
        i += 1


def rule(name, args, cwd, in_loop):
    """Return (key, whether it needs a polling loop) for a non-recursive command, else None."""
    if name in ("pgrep", "pkill"):
        selfmatch = any(t == "--full" or short_flag(t, "f") for t in args)
        return ("pid", False) if in_loop and selfmatch else None
    if name == "ps":
        return ("pid", False) if in_loop else None
    if name == "gh":
        sub = args[skip_options(args, GH_VALUE_OPTS) :]
        if sub[:2] == ["pr", "checks"] and "--watch" in sub:
            return "gh", False
        return ("gh", True) if in_loop and sub[:1] and sub[0] in GH_POLLED else None
    if name == "inotifywait":
        paths = (commits.resolve(cwd, p) for p in inotify_paths(args))
        return ("inotify", False) if any(commits.contains(SCRATCH, p) for p in paths) else None
    return None


def new_loop(kind, bounded):
    return {"kind": kind, "bounded": bounded, "sleeps": False, "pending": [], "header": False}


def close(loop, enclosing):
    """Yield a closed loop's pending keys if it polls, else hand them to the enclosing loop."""
    if loop["kind"] in POLLING or loop["sleeps"]:
        yield from loop["pending"]
    elif enclosing:
        enclosing[-1]["pending"] += loop["pending"]


def check(words, cwd, bounded, loops):
    """Yield violation keys for one simple command run inside the open loops.
    A key that only a polling loop makes a violation waits in the innermost loop
    until that loop closes and shows whether it polls."""
    words, wrapped = unwrap(words)
    if not words:
        return
    bounded = bounded or wrapped
    name, args = os.path.basename(words[0]), words[1:]
    if name == "sleep":
        for loop in loops:
            loop["sleeps"] = True
    elif name in SHELLS:
        script = shell_script(args)
        if script is not None:
            yield from scan(script, cwd, bounded, loops)
    elif name == "watch":
        rest = args[skip_options(args, WATCH_VALUE_OPTS) :]
        watched = new_loop("watch", True)
        yield from scan(" ".join(rest), cwd, bounded, loops + [watched])
        yield from close(watched, loops)
    else:
        found = rule(name, args, cwd, bool(loops))
        if found and found[1]:
            loops[-1]["pending"].append(found[0])
        elif found:
            yield found[0]


def scan(command, cwd, bounded=False, outer=()):
    """Yield violation keys for a shell command string, given the loops around it."""
    command = drop_heredocs(command.replace("\\\n", "")).replace("\n", "\n;")
    event = {"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}}
    loops = list(outer)
    for seg_cwd, segment in commits.commands(event):
        for piece, following in pieces(segment):
            if len(loops) > len(outer) and loops[-1]["header"]:
                if piece[0] != "do":
                    loops[-1]["bounded"] = True
                    continue
                loops[-1]["header"] = False
            words = strip_prefixes(piece)
            if words[:1] == ["done"]:
                if len(loops) > len(outer):
                    loop = loops.pop()
                    if loop["kind"] in UNBOUNDED and loop["sleeps"] and not loop["bounded"]:
                        yield "unbounded"
                    yield from close(loop, loops)
                continue
            if words[:1] and words[0] in LOOPS:
                kind, words = words[0], strip_prefixes(words[1:])
                if kind == "for":
                    cstyle = words == [] and (following or "").startswith("((")
                    kind, words = ("cfor" if cstyle else "for"), []
                loops.append(new_loop(kind, bounded or counted(words)))
                loops[-1]["header"] = kind == "cfor"
            yield from check(words, seg_cwd, bounded, loops)
    while len(loops) > len(outer):
        yield from close(loops.pop(), loops)


def violations(event):
    """Yield each distinct violation key in a Bash payload."""
    bash = commits.bash_command(event)
    if bash is not None:
        yield from dict.fromkeys(scan(bash[1], bash[0]))


def main():
    found = list(violations(commits.payload()))
    if found:
        lines = "\n".join(f"- {MESSAGES[key].format(scratch=SCRATCH)}" for key in found)
        print(json.dumps(commits.deny(f"Blocked fragile wait:\n{lines}")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
