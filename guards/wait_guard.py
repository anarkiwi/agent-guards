#!/usr/bin/python3
"""PreToolUse guard denying hand-rolled waits and verifications in a Bash command.
Denies what policy.json's waiter registry says each waiter replaces, probes polled in
a loop or run after a fixed sleep, state-changing commands piped into a filter that
hides their exit code, unbounded sleeping loops and inotifywait on NFS, naming the
replacement for each. A token scanner, not a shell interpreter: heuristic, and
unparseable commands are allowed."""

import os
import re
import sys

import commits
import waiters

SCRATCH = "/scratch"
PREFIXES = frozenset({"!", "{", "}", "if", "then", "else", "elif", "do", "time", "fi"})
LOOPS = frozenset({"while", "until", "for"})
POLLING = frozenset({"while", "until", "cfor", "watch"})
UNBOUNDED = frozenset({"while", "until", "cfor"})
SHELLS = frozenset({"bash", "sh", "zsh"})
COUNTER_TESTS = frozenset({"-lt", "-le", "-gt", "-ge"})
WATCH_VALUE_OPTS = frozenset({"-n", "--interval"})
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
SLEEP_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
SLEEP_ARG = re.compile(r"(\d+(?:\.\d*)?|\.\d+|inf(?:inity)?)([smhd]?)")


def messages(registry):
    """The deny text of each fixed rule, naming the registry's waiters."""
    return {
        "unbounded": (
            "Unbounded wait loop: a `while`/`until`/`for ((;;))` loop that sleeps has no "
            f"deadline. Bound it with {BOUNDED_POLL}; for a process use "
            f"`{registry.waiters['pid']['usage']}`; for a PR use "
            f"`{registry.waiters['pr']['usage']}`."
        ),
        "inotify": (
            f"inotifywait under {SCRATCH}: it is NFS, and inotify misses changes made from "
            f"other hosts. Use a bounded poll instead: {BOUNDED_POLL}."
        ),
        "watcher": registry.waiting["watchers"]["why"],
        "foreground": (
            "`agent-wait` and `pr-wait` block until what they watch finishes, so in the "
            "foreground they stall the session and die at the tool's timeout. Set "
            "run_in_background on this Bash call and act on the exit notification."
        ),
    }


def describe(registry, key):
    """The deny text for a violation key."""
    kind, _, rest = key.partition(":")
    if kind == "hidden":
        words, _, sink = rest.partition("|")
        return (
            f"`{words}` piped into `{sink}` hides its exit code, so a failure reads as "
            f"success. Run it unpiped, put `set -o pipefail;` first, or keep its whole output "
            f"with `{registry.waiters['cmd']['usage'].replace('<command...>', words + ' ...')}`."
        )
    fixed = messages(registry)
    return fixed[key] if key in fixed else registry.message(key)


def counted(condition):
    """Return whether a loop condition is a numeric test, as a counter bounding the loop."""
    return any(token in COUNTER_TESTS for token in condition)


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


def sleep_seconds(args):
    """Seconds a `sleep` call lasts, 0 when an argument is not a duration sleep accepts."""
    total = 0.0
    for arg in args:
        match = SLEEP_ARG.fullmatch(arg)
        if not match:
            return 0.0
        total += float(match.group(1)) * SLEEP_UNITS[match.group(2)]
    return total


def inotify_rule(args, cwd):
    paths = (commits.resolve(cwd, p) for p in inotify_paths(args))
    return any(commits.contains(SCRATCH, p) for p in paths)


def rules(registry, words, cwd, loops, state):
    """Yield (key, whether only a polling loop makes it a violation) for one command."""
    name, args = os.path.basename(words[0]), words[1:]
    matched = False
    for key, pattern in registry.replaced(words):
        loop, group = pattern.get("loop"), pattern.get("with")
        if group and not state["groups"].get(group):
            continue
        if loop == "polling" and loops:
            matched = True
            yield key, True
            break
        if loop is None or (loop == "any" and loops):
            matched = True
            yield key, False
            break
    if name == "inotifywait" and inotify_rule(args, cwd):
        yield "inotify", False
    probe = None if matched else registry.probe(words)
    if probe is not None:
        concrete = registry.suggestion(probe, words)
        probe = f"{probe}={concrete}" if concrete else str(probe)
    if probe is not None and loops:
        yield f"poll:{probe}", True
    elif probe is not None and state["slept"]:
        yield f"sleep:{probe}", False


def new_loop(kind, bounded):
    return {"kind": kind, "bounded": bounded, "sleeps": False, "pending": [], "header": False}


def close(loop, enclosing):
    """Yield a closed loop's pending keys if it polls, else hand them to the enclosing loop."""
    if loop["kind"] in POLLING or loop["sleeps"]:
        yield from loop["pending"]
    elif enclosing:
        enclosing[-1]["pending"] += loop["pending"]


def check(words, cwd, bounded, loops, state):
    """Yield violation keys for one simple command run inside the open loops.
    A key that only a polling loop makes a violation waits in the innermost loop
    until that loop closes and shows whether it polls."""
    run = commits.unwrap(words)
    words = run.argv
    if not words:
        return
    bounded = bounded or "timeout" in run.wrappers
    name, args = os.path.basename(words[0]), words[1:]
    for key, polling in rules(state["registry"], words, cwd, loops, state):
        if polling:
            loops[-1]["pending"].append(key)
        else:
            yield key
    if name == "sleep":
        for loop in loops:
            loop["sleeps"] = True
        if not loops and sleep_seconds(args) >= state["registry"].sleep_seconds:
            state["slept"] = True
    elif name in SHELLS:
        script = commits.shell_script(args)
        if script is not None:
            yield from scan(script, cwd, bounded, loops, state)
    elif name == "watch":
        rest = args[skip_options(args, WATCH_VALUE_OPTS) :]
        watched = new_loop("watch", True)
        yield from scan(" ".join(rest), cwd, bounded, loops + [watched], state)
        yield from close(watched, loops)


def calls(command):
    """Every simple command a shell command string runs, unwrapped, `sh -c` scripts and
    `watch` commands included."""
    for argv in commits.segments(command):
        words = strip_prefixes(commits.unwrap(argv).argv)
        if not words:
            continue
        yield words
        name = os.path.basename(words[0])
        script = commits.shell_script(words[1:]) if name in SHELLS else None
        if name == "watch":
            script = " ".join(words[1 + skip_options(words[1:], WATCH_VALUE_OPTS) :])
        if script:
            yield from calls(script)


def new_state(registry, command):
    """The scan state of one call: the registry, whether a sleep came, and which `with`
    groups of commands the whole call runs."""
    run = list(calls(command))
    groups = {
        group: any(registry.in_group(group, argv) for argv in run) for group in waiters.GROUPS
    }
    return {"registry": registry, "slept": False, "groups": groups, "calls": run}


def waits_on_waiter(registry, run):
    """Whether a call waits on a waiter: it runs a PID wait, or a waiter around a command,
    and names `agent-wait` or `pr-wait` other than as that waiter or `agent-wait list`."""
    names = registry.waiting["watchers"]["commands"]
    waiting, named = False, False
    for argv in run:
        is_waiter, skipped, waits = registry.watcher(argv)
        if skipped:
            continue
        waits = waits or registry.in_group("pid_waits", argv)
        waiting = waiting or waits
        tokens = argv[1:] if is_waiter and waits else argv
        named = named or any(n in token for token in tokens for n in names)
    return waiting and named


def scan(command, cwd, bounded=False, outer=(), state=None):
    """Yield violation keys for a shell command string, given the loops around it."""
    state = state if state is not None else new_state(waiters.load(), command)
    event = {"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}}
    loops = list(outer)
    for seg_cwd, piece in commits.commands(event):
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
                cstyle = words == []
                kind, words = ("cfor" if cstyle else "for"), []
            elif commits.unwrap(words).argv[:1] == ["read"]:
                kind = "read"
            loops.append(new_loop(kind, bounded or counted(words)))
            loops[-1]["header"] = kind == "cfor"
        yield from check(words, seg_cwd, bounded, loops, state)
    while len(loops) > len(outer):
        yield from close(loops.pop(), loops)


def enables_pipefail(args, on=False):
    """Whether pipefail is on after `set` or a shell takes args, given whether it was before."""
    for flag, value in zip(args, args[1:]):
        if value == "pipefail" and flag[:1] in "-+" and flag[1:2] != flag[:1] and flag[-1] == "o":
            on = flag[0] == "-"
    return on


def hidden_exits(registry, command, pipefail=False):
    """Yield a key for each state-changing command piped into a filter without pipefail."""
    piped = None
    for argv, separator in commits.chain(command):
        words = strip_prefixes(commits.unwrap(argv).argv)
        name = os.path.basename(words[0]) if words else ""
        if name == "set":
            pipefail = enables_pipefail(words[1:], pipefail)
        elif name in SHELLS:
            script = commits.shell_script(words[1:])
            if script is not None:
                yield from hidden_exits(registry, script, enables_pipefail(words[1:], pipefail))
        if piped and name in registry.filters and not pipefail:
            yield f"hidden:{' '.join(piped)}|{name}"
        piped = registry.state_changing(words) if words and commits.is_pipe(separator) else None


def claude_shaped(event):
    """Whether a payload comes from Claude Code: a transcript, and none of Codex's turn ids."""
    return "transcript_path" in event and "turn_id" not in event


def foreground(event):
    """Whether a Claude Bash call runs agent-wait or pr-wait outside run_in_background."""
    tool_input = event.get("tool_input") or {}
    if not claude_shaped(event) or tool_input.get("run_in_background"):
        return False
    registry = waiters.load()
    for argv in commits.segments(tool_input.get("command", "")):
        is_waiter, skipped, _ = registry.watcher(commits.unwrap(argv).argv)
        if is_waiter and not skipped:
            return True
    return False


def violations(event):
    """Yield each distinct violation key in a Bash payload."""
    bash = commits.bash_command(event)
    if bash is None:
        return
    registry = waiters.load()
    state = new_state(registry, bash[1])
    found = list(scan(bash[1], bash[0], state=state))
    if waits_on_waiter(registry, state["calls"]):
        found.append("watcher")
    found += hidden_exits(registry, bash[1])
    if foreground(event):
        found.append("foreground")
    yield from dict.fromkeys(found)


def explain(found):
    registry = waiters.load()
    lines = "\n".join(f"- {describe(registry, key)}" for key in found)
    return f"Blocked hand-rolled wait:\n{lines}"


def main():
    return commits.deny_found(list(violations(commits.payload())), explain)


if __name__ == "__main__":
    sys.exit(main())
