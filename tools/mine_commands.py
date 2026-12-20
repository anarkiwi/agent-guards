#!/usr/bin/env python3
"""Mine shell tool calls from Claude Code, Codex and opencode session logs into a JSON
fixture file, and report which of them the current wait guard would deny."""

import argparse
import collections
import json
import shlex
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent / "guards"))
# pylint: disable=wrong-import-position
import wait_guard
import waiters

# pylint: enable=wrong-import-position

HOME = Path.home()
DEFAULTS = {
    "claude": HOME / ".claude" / "projects",
    "codex": HOME / ".codex" / "sessions",
    "opencode": HOME / ".local" / "share" / "opencode" / "storage" / "part",
}
CODEX_SHELLS = frozenset({"shell", "exec_command", "shell_command", "local_shell"})
SHELL_FLAGS = frozenset({"-c", "-lc", "-ic", "-lic"})
EXAMPLES = 3


def lines(path):
    """Each JSON object of a JSON-lines file, skipping lines that do not parse."""
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def script(command):
    """The shell text of a command given as a string or as an argv list."""
    if isinstance(command, str):
        return command
    if not isinstance(command, list) or not all(isinstance(w, str) for w in command):
        return None
    if len(command) == 3 and command[1] in SHELL_FLAGS:
        return command[2]
    return shlex.join(command)


def claude(path):
    """(command, cwd, background) per Bash tool_use in a Claude Code transcript."""
    for record in lines(path):
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for item in content if isinstance(content, list) else ():
            if (
                isinstance(item, dict)
                and item.get("type") == "tool_use"
                and item.get("name") == "Bash"
            ):
                tool_input = item.get("input") or {}
                if isinstance(tool_input.get("command"), str):
                    background = bool(tool_input.get("run_in_background"))
                    yield tool_input["command"], record.get("cwd"), background


def codex_call(payload):
    """(command, cwd) for one Codex response item that runs a shell command, else None."""
    if payload.get("type") == "local_shell_call":
        action = payload.get("action") or {}
        return script(action.get("command")), action.get("working_directory")
    if payload.get("type") != "function_call" or payload.get("name") not in CODEX_SHELLS:
        return None
    try:
        arguments = json.loads(payload.get("arguments") or "{}")
    except ValueError:
        return None
    if not isinstance(arguments, dict):
        return None
    command = arguments.get("command", arguments.get("cmd"))
    return script(command), arguments.get("workdir")


def codex(path):
    """(command, cwd, background) per shell call in a Codex rollout."""
    for record in lines(path):
        payload = record.get("payload")
        found = codex_call(payload) if isinstance(payload, dict) else None
        if found and found[0]:
            yield found[0], found[1], False


def opencode(path):
    """(command, cwd, background) for an opencode bash tool part."""
    try:
        part = json.loads(Path(path).read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return
    if not isinstance(part, dict) or part.get("type") != "tool" or part.get("tool") != "bash":
        return
    tool_input = (part.get("state") or {}).get("input") or {}
    if isinstance(tool_input.get("command"), str):
        yield tool_input["command"], tool_input.get("workdir"), False


READERS = {
    "claude": (claude, "*.jsonl"),
    "codex": (codex, "*.jsonl"),
    "opencode": (opencode, "*.json"),
}


def hook_payload(client, command, cwd, background):
    """The hook payload this client would send the guard for a shell call."""
    event = {
        "tool_name": "Bash",
        "cwd": cwd or "/",
        "tool_input": {"command": command},
    }
    if client == "claude":
        event["transcript_path"] = "transcript.jsonl"
        event["tool_input"]["run_in_background"] = background
    elif client == "codex":
        event["turn_id"] = "turn"
    return event


def files(roots):
    """(client, path) for every session log under each client's root."""
    found = []
    for client, root in roots.items():
        if root and Path(root).is_dir():
            pattern = READERS[client][1]
            found += [(client, path) for path in sorted(Path(root).rglob(pattern))]
    return found


def progress(done, total, commands, denied):
    width = 30
    filled = width * done // max(total, 1)
    meter = "#" * filled + "." * (width - filled)
    print(
        f"\rmine [{meter}] {done}/{total} files, {commands} commands, {denied} denied",
        end="" if done < total else "\n",
        file=sys.stderr,
        flush=True,
    )


def mine(roots):
    """Distinct shell calls under roots, each with its occurrence count and denial keys."""
    sources = files(roots)
    seen = {}
    denied = 0
    for done, (client, path) in enumerate(sources, 1):
        for command, cwd, background in READERS[client][0](path):
            key = (client, command, background)
            if key in seen:
                seen[key]["count"] += 1
                continue
            keys = list(wait_guard.violations(hook_payload(client, command, cwd, background)))
            denied += bool(keys)
            seen[key] = {
                "client": client,
                "source": str(path),
                "command": command,
                "cwd": cwd,
                "background": background,
                "count": 1,
                "denied": keys,
            }
        progress(done, len(sources), len(seen), denied)
    return list(seen.values())


def report(records, registry):
    """Text summary: how many calls each rule denies, with a few examples of each."""
    by_key = collections.defaultdict(list)
    for record in records:
        for key in record["denied"]:
            by_key[key].append(record)
    total = sum(r["count"] for r in records)
    denied = sum(1 for record in records if record["denied"])
    out = [f"{len(records)} distinct shell calls ({total} in all); {denied} denied"]
    for key, hits in sorted(by_key.items(), key=lambda item: -len(item[1])):
        out.append(f"\n{key} x{len(hits)}: {wait_guard.describe(registry, key)[:160]}")
        for hit in hits[:EXAMPLES]:
            out.append(f"    [{hit['client']}] {hit['command'][:200]!r}")
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for client, default in DEFAULTS.items():
        parser.add_argument(f"--{client}", default=str(default), help=f"{client} logs root")
    parser.add_argument("-o", "--output", help="JSON fixture file (default: stdout)")
    parser.add_argument("--denied-only", action="store_true", help="keep only denied calls")
    args = parser.parse_args(argv)
    roots = {client: getattr(args, client) for client in DEFAULTS}
    records = mine(roots)
    print(report(records, waiters.load()), file=sys.stderr)
    if args.denied_only:
        records = [r for r in records if r["denied"]]
    text = json.dumps(records, indent=1) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
