#!/usr/bin/env python3
"""Render the installed agent-guards tree for every client from policy.json.

Writes, under the output directory, the absolute layout every client image
carries: the guards, the git hooks directory, agent-wait and pr-wait, the waiter
registry, each client's hook configuration and its directives file. See docs/clients.md."""

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

import jinja2

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT / "guards"))
import waiters  # pylint: disable=wrong-import-position

GUARD_DIR = "usr/local/lib/agent-guards"
SHARE_DIR = "usr/local/share/agent-guards"
PR_WAIT = "usr/local/bin/pr-wait"
AGENT_WAIT = "usr/local/bin/agent-wait"
AGENT_CI = "usr/local/bin/agent-ci"
KNOWN_HOSTS = f"{GUARD_DIR}/fleet/known_hosts.py"
BUILDER = f"{GUARD_DIR}/fleet/builder.py"
GIT_HOOKS = f"{GUARD_DIR}/git-hooks"
INSTALLED_GUARDS = Path("/") / GUARD_DIR
# git hook name -> the module its shim runs.
GIT_HOOK_MODULES = {
    "commit-msg": "commit_msg.py",
    "pre-commit": "pre_commit.py",
    "pre-merge-commit": "pre_merge_commit.py",
    "pre-push": "pre_push.py",
    "reference-transaction": "ref_transaction.py",
}
GIT_WRAPPER = f"{GUARD_DIR}/git-wrapper"
GIT_WRAPPER_SHIM = (
    f"#!/bin/sh\nexec /usr/bin/python3 -I -S {INSTALLED_GUARDS}/git_wrapper.py "
    f'/{GIT_HOOKS} "$@"\n'
)
AGENT_WAIT_SHIM = f'#!/bin/sh\nexec /usr/bin/python3 {INSTALLED_GUARDS}/agent_wait.py "$@"\n'
PR_WAIT_SHIM = f'#!/bin/sh\nexec /usr/bin/python3 {INSTALLED_GUARDS}/pr_wait.py "$@"\n'
TOOLS = ("pr_wait.py", "agent_wait.py", "gh_kinds.py", "watch_core.py")
NOT_INSTALLED = {"conftest.py", "hooktest.py"}
CLASSES = ("shell", "write")
DIRECTIVES = {"claude": "CLAUDE.md", "codex": "AGENTS.md", "opencode": "AGENTS.md"}


class PolicyError(ValueError):
    """policy.json names a client, class or guard that does not exist."""


def guard_sources(guards):
    """Every module under guards that is installed: all but tests and test fixtures."""
    return sorted(
        path
        for path in Path(guards).glob("*.py")
        if not path.name.startswith("test_") and path.name not in NOT_INSTALLED
    )


def check(policy, guard_names):
    """Raise PolicyError unless every client covers every class and every guard exists."""
    clients = policy["clients"]
    if set(clients) != set(DIRECTIVES):
        raise PolicyError(f"clients must be {sorted(DIRECTIVES)}, not {sorted(clients)}")
    for name, matchers in clients.items():
        if set(matchers) != set(CLASSES):
            raise PolicyError(f"{name} must map exactly the classes {list(CLASSES)}")
    for event, groups in policy["events"].items():
        for group in groups:
            if event == "PreToolUse" and group.get("class") not in CLASSES:
                raise PolicyError(f"PreToolUse group has unknown class {group.get('class')!r}")
            missing = [g for g in group["guards"] if g not in guard_names]
            if missing:
                raise PolicyError(f"{event} names missing guards {missing}")


def matcher(policy, client, group):
    """The client's matcher for a hook group: its tool regex for a class, else the group's."""
    if "class" in group:
        return policy["clients"][client][group["class"]]
    return group["matcher"]


def hooks(policy, client):
    """The `{"hooks": {...}}` document Claude Code and Codex both read, for client."""
    events = {}
    for event, groups in policy["events"].items():
        events[event] = [
            {
                "matcher": matcher(policy, client, group),
                "hooks": [
                    {
                        "type": "command",
                        "command": str(INSTALLED_GUARDS / f"{name}.py"),
                        **({"timeout": group["timeout"]} if "timeout" in group else {}),
                    }
                    for name in group["guards"]
                ],
            }
            for group in groups
        ]
    return {"hooks": events}


def directives(template, client, registry):
    """The client's directives file, rendered from the shared Jinja2 template and the
    waiter registry."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(Path(template).parent),
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=jinja2.StrictUndefined,
        autoescape=False,
    )
    filters = registry.waiting["filters"]
    named = ", ".join(f"`{f}`" for f in filters[:-1]) + f" or `{filters[-1]}`"
    return env.get_template(Path(template).name).render(
        client=client, waiters=registry.table(), filters=named
    )


def hook_shim(module):
    """The git hook script running an installed guard module with the hook's arguments."""
    return f'#!/bin/sh\nexec /usr/bin/python3 {INSTALLED_GUARDS}/{module} "$@"\n'


def as_json(document):
    return json.dumps(document, indent=2) + "\n"


def plan(root, policy_path):
    """(relative path, mode, bytes) for every file of the tree."""
    root = Path(root)
    policy_text = Path(policy_path).read_text(encoding="utf-8")
    policy = json.loads(policy_text)
    sources = guard_sources(root / "guards")
    check(policy, {path.stem for path in sources})
    registry = waiters.Registry(policy)
    files = [(f"{GUARD_DIR}/{path.name}", 0o755, path.read_bytes()) for path in sources]
    files += [
        (f"{GUARD_DIR}/{name}", 0o755, (root / "tools" / name).read_bytes()) for name in TOOLS
    ]
    files.append((f"{GUARD_DIR}/policy.json", 0o644, policy_text))
    files.append((PR_WAIT, 0o755, PR_WAIT_SHIM))
    files.append((AGENT_WAIT, 0o755, AGENT_WAIT_SHIM))
    files.append((AGENT_CI, 0o755, (root / "tools" / "agent-ci").read_bytes()))
    files.append((KNOWN_HOSTS, 0o755, (root / "fleet" / "known_hosts.py").read_bytes()))
    files.append((BUILDER, 0o755, (root / "fleet" / "builder.py").read_bytes()))
    for hook, module in GIT_HOOK_MODULES.items():
        files.append((f"{GIT_HOOKS}/{hook}", 0o755, hook_shim(module)))
    files.append((GIT_WRAPPER, 0o755, GIT_WRAPPER_SHIM))
    for client in ("claude", "codex"):
        files.append((f"{SHARE_DIR}/{client}/hooks.json", 0o644, as_json(hooks(policy, client))))
    files.append((f"{SHARE_DIR}/opencode/policy.json", 0o644, policy_text))
    files.append(
        (
            f"{SHARE_DIR}/opencode/guards.js",
            0o644,
            (root / "adapters" / "opencode" / "guards.js").read_bytes(),
        )
    )
    template = root / "directives" / "AGENTS.md.j2"
    for client, name in DIRECTIVES.items():
        files.append(
            (f"{SHARE_DIR}/{client}/{name}", 0o644, directives(template, client, registry))
        )
    return files


def write(out, files):
    """Write files under out with their modes, one progress line per file."""
    out = Path(out)
    for done, (rel, mode, content) in enumerate(files, 1):
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode() if isinstance(content, str) else content
        dest.write_bytes(data)
        os.chmod(dest, mode)
        print(f"render [{done}/{len(files)}] {mode:o} /{rel}", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", help="directory the absolute layout is written under")
    parser.add_argument("--root", default=str(ROOT), help="agent-guards checkout")
    parser.add_argument("--policy", help="policy file (default: <root>/policy.json)")
    parser.add_argument("--clean", action="store_true", help="empty out before writing")
    args = parser.parse_args(argv)
    try:
        files = plan(args.root, args.policy or Path(args.root) / "policy.json")
    except (ValueError, KeyError, OSError, jinja2.TemplateError) as exc:
        print(f"render: {exc!r}", file=sys.stderr)
        return 1
    if args.clean:
        shutil.rmtree(args.out, ignore_errors=True)
    write(args.out, files)
    return 0


if __name__ == "__main__":
    sys.exit(main())
