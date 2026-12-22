#!/usr/bin/python3
"""Shared install and use restrictions for shell hooks and outgoing trees."""

from collections import Counter
import json
from pathlib import Path
import re
import sys

import yaml

import commits
import tool_inputs


def rules():
    here = Path(__file__).resolve().parent
    policy = here / "policy.json"
    if not policy.exists():
        policy = here.parent / "policy.json"
    return json.loads(policy.read_text(encoding="utf-8"))["restricted_tools"]


RULES = rules()
LOOKUP = {
    (kind, value): name
    for name, rule in RULES.items()
    for kind in ("packages", "modules", "commands", "apt")
    for value in rule.get(kind, [])
}


def repository(cwd, remote="origin"):
    url = commits.git(cwd, "remote", "get-url", "--push", remote, text=True) or remote
    match = re.fullmatch(
        r"(?:https://|ssh://git@|git@)github\.com[/:]([\w.-]+/[\w.-]+?)(?:\.git)?/?",
        url.strip(),
        re.I,
    )
    return match[1].lower() if match else None


def approved(name, repo, kind, path):
    approval = RULES[name].get("approvals", {}).get(repo, {})
    if not approval.get("reason"):
        return False
    if kind in approval.get("allow", ()):
        return True
    if kind == "dev" and path == Path("pyproject.toml"):
        return approval.get("dev_extra", False)
    return kind == "modules" and str(path) in approval.get("imports", ())


def message(name):
    return (
        f"Blocked by agent-guards: {name}. {RULES[name]['redirect']} "
        "Request a scoped approval in agent-guards if required."
    )


def permitted(name, kind, cwd, root):
    if root and kind in ("dev", "modules"):
        top = commits.toplevel(root.parent if kind == "modules" else root)
        path = root / "pyproject.toml" if kind == "dev" else root
        if top and path.resolve().is_relative_to(top):
            return approved(name, repository(top), kind, path.resolve().relative_to(top))
    return bool(cwd and approved(name, repository(cwd), kind, None))


def invocations(event):
    bash = commits.bash_command(event)
    if bash:
        cwd, script = bash
        for item in tool_inputs.heredocs(script):
            yield cwd, item
    for cwd, segment in commits.commands(event, strict=True):
        run = commits.unwrap(segment)
        for path in run.chdir:
            cwd = commits.follow(cwd, path)
        for item in tool_inputs.command(run.argv, cwd):
            yield cwd, item


def violations(event):
    try:
        for cwd, (kind, value, root) in invocations(event):
            name = LOOKUP.get(("packages" if kind == "dev" else kind, value))
            if name and not permitted(name, kind, cwd, root):
                yield message(name)
    except (OSError, TypeError, ValueError, AttributeError, KeyError) as exc:
        yield f"Cannot check tool policy: {exc}"


def matches(path, blob):
    found = Counter()
    if path.suffix == ".py" and not any(
        mod.encode() in blob for rule in RULES.values() for mod in rule.get("modules", ())
    ):
        return found
    try:
        for kind, value, detail in tool_inputs.declarations(path, blob.decode()):
            name = LOOKUP.get(("packages" if kind == "dev" else kind, value))
            if name:
                found[name, kind, detail] += 1
    except (ValueError, TypeError, AttributeError, KeyError, yaml.YAMLError):
        pass
    return found


def verify(changes, remote, blobs):
    errors = []
    for path, old, new in changes:
        added = matches(path, blobs[new]) - (matches(path, blobs[old]) if old else Counter())
        for name, kind, _ in added:
            if not approved(name, repository(".", remote), kind, path):
                errors.append(f"{path}: {message(name)}")
    if errors:
        raise ValueError("\n".join(errors))


if __name__ == "__main__":
    sys.exit(commits.deny_found(list(dict.fromkeys(violations(commits.payload()))), "\n".join))
