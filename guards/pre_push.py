#!/usr/bin/python3
"""Check dependencies, Python files and Cargo workspaces on outgoing branches."""

from collections import defaultdict
from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import check_results
import ci_budget
import partial_scan
import ci_versions
import commits
import merge_turn
import precision_audit
import precision_check
import pypi_check
import pypi_inputs
import pytest_policy
import tool_policy
from ref_transaction import git, FILE_MODES, read_blobs

INPUTS = (
    "*.rs",
    "Cargo.toml",
    "Cargo.lock",
    "rustfmt.toml",
    ".rustfmt.toml",
    "rust-toolchain",
    "rust-toolchain.toml",
    ".cargo/config",
    ".cargo/config.toml",
)


def baseline(tip, old, remote):
    """Choose the old tip or the first-parent fork of a new branch."""
    if old.strip("0"):
        if commits.git(".", "cat-file", "-e", old) is not None:
            return old
    elif git("for-each-ref", "--count=1", f"refs/remotes/{remote}/"):
        history = git(
            "rev-list", "--boundary", "--first-parent", tip, "--not", f"--remotes={remote}"
        ).splitlines()
        if not history:
            return tip
        if history[-1].startswith(b"-"):
            return history[-1][1:].decode()
    return git("hash-object", "-t", "tree", "--stdin", data=b"").strip().decode()


def changed_inputs(base, tip):
    """Read object names without consulting the index or the working tree."""
    patterns = [f":(glob)**/{name}" for name in ("*.py", *INPUTS, *pypi_inputs.INPUTS)]
    raw = git("diff", "--raw", "--no-abbrev", "--no-renames", "-z", base, tip, "--", *patterns)
    fields = raw.split(b"\0")
    for entry, name in zip(fields[::2], fields[1::2]):
        before, after, old, new, _ = entry.decode().lstrip(":").split()
        yield Path(os.fsdecode(name)), old if before in FILE_MODES else None, (
            new if after in FILE_MODES else None
        )


def branch_updates(data):
    for line in data.decode(errors="surrogateescape").splitlines():
        _, tip, destination, old = line.split()
        if destination.startswith("refs/heads/") and tip.strip("0"):
            yield destination.removeprefix("refs/heads/"), tip, old


def integration_only(old, tip, base):
    """A rewritten head exactly matching a clean integration with a newer base."""
    if not base or commits.git(".", "merge-base", "--is-ancestor", base, tip) is None:
        return False
    if commits.git(".", "merge-base", "--is-ancestor", base, old) is not None:
        return False
    if commits.git(".", "merge-base", "--is-ancestor", old, tip) is not None:
        return False
    merged = commits.git(".", "merge-tree", "--write-tree", base, old)
    return bool(merged) and merged == git("rev-parse", f"{tip}^{{tree}}")


def check_turns(data, remote, destination):
    outgoing = [(ref, tip, old) for ref, tip, old in branch_updates(data) if old.strip("0")]
    repo = outgoing and tool_policy.repository(".", destination)
    if not repo:
        return
    for owner in merge_turn.reservations(repo):
        tracking = f"refs/remotes/{remote}/{owner['base']}"
        for branch, tip, old in outgoing:
            if branch in owner["waiting"] and (
                integration_only(old, tip, owner["base_sha"])
                or integration_only(old, tip, tracking)
            ):
                raise ValueError(
                    f"defer rebase of {branch}: PR #{owner['number']} owns {owner['base']}; "
                    f"run agent-wait pr {owner['waiting'][branch]} --merge to wait for your turn"
                )


@dataclass
class Plan:
    """Checks for one tip shared by all branches that point to it."""

    files: set[Path] = field(default_factory=set)
    audit: bool = False


def updates(data, remote, destination_url=None):
    plans = defaultdict(Plan)
    branches = set()
    dependencies = set()
    sources = set()
    for branch, tip, old in branch_updates(data):
        branches.add(branch)
        base = baseline(tip, old, remote)
        plans[tip].audit |= precision_audit.required(base, tip)
        for path, before, after in changed_inputs(base, tip):
            if any(path.match(pattern) for pattern in INPUTS):
                plans[tip].files.add(path)
            elif after and before != after:
                if path.suffix == ".py":
                    sources.add((path, before, after))
                    plans[tip].files.add(path)
                else:
                    dependencies.add((path, before, after))
    sources.update(dependencies)
    blobs = read_blobs(oid for _, old, new in sources for oid in (old, new) if oid)
    tool_policy.verify(sources, destination_url or remote, blobs)
    precision_check.verify(sources, blobs)
    if dependencies:
        pypi_check.verify(dependencies, blobs)
    return plans, branches


def workspaces(root, changes, env):
    """Ask Cargo to resolve membership for each touched package."""
    packages = set()
    for path in changes:
        for parent in path.parents:
            if (root / parent / "Cargo.toml").is_file():
                packages.add(root / parent)
                break
        else:
            packages.update(p.parent for p in root.rglob("Cargo.toml"))
            break
    roots = set()
    for package in sorted(packages):
        manifest = subprocess.check_output(
            ["cargo", "locate-project", "--workspace", "--message-format", "plain"],
            cwd=package,
            env=env,
            text=True,
        )
        roots.add(Path(manifest.strip()).parent)
    return sorted(roots)


def lint_python(root, paths, env, tip):
    """Batch changed files under their closest CI working directory."""
    directories = {Path(d) for d in ci_versions.directories(root, "pylint")}
    batches = defaultdict(list)
    for path in sorted(paths):
        for parent in path.parents:
            if parent in directories:
                batches[parent].append("./" + str(path.relative_to(parent)))
                break
    for directory, files in batches.items():
        mismatch = ci_versions.mismatch(root, str(directory), "pylint")
        if mismatch:
            raise ValueError(f"{mismatch.complaint}. {mismatch.fix}")
        print(
            f"{tip[:12]} {directory}: pylint ({len(files)} files)",
            file=sys.stderr,
            flush=True,
        )
        subprocess.run(["pylint", *files], cwd=root / directory, env=env, check=True)


def validate(tip, plan, passed, remaining):
    """Materialize the outgoing tree with a private index, leaving the checkout alone."""
    target = git("rev-parse", "--path-format=absolute", "--git-common-dir").rstrip()
    env = os.environ.copy()
    for key in git("rev-parse", "--local-env-vars").decode().splitlines():
        env.pop(key, None)
    env["CARGO_TARGET_DIR"] = os.fsdecode(target) + "/agent-guards/target"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "src"
        root.mkdir()
        subprocess.run(
            [
                commits.GIT,
                "--work-tree",
                str(root),
                "read-tree",
                "--reset",
                "-u",
                "--no-sparse-checkout",
                tip,
            ],
            env={**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")},
            check=True,
        )
        if plan.audit:
            precision_audit.run(root, env, tip)
        python = {path for path in plan.files if path.suffix == ".py"}
        if python:
            lint_python(root, python, env, tip)
            if remaining:
                remaining = partial_scan.scan(root, python, env, passed, remaining)
        for workspace in workspaces(root, plan.files - python, env):
            locked = ["--locked"] if (workspace / "Cargo.lock").is_file() else []
            for args in (
                ["fmt", "--all", "--check"],
                ["clippy", "--workspace", "--all-targets", *locked, "--", "-D", "warnings"],
            ):
                print(
                    f"{tip[:12]} {workspace.relative_to(root)}: cargo {' '.join(args)}",
                    file=sys.stderr,
                    flush=True,
                )
                subprocess.run(["cargo", *args], cwd=workspace, env=env, check=True)

    return remaining


def main(argv=None, data=None):
    argv = sys.argv[1:] if argv is None else argv
    data = sys.stdin.buffer.read() if data is None else data
    try:
        remaining = partial_scan.BUDGET
        destination = argv[1] if len(argv) > 1 else argv[0]
        plans, branches = updates(data, argv[0], destination)
        if branches and not ci_budget.admit(destination, branches):
            return 1
        for tip, plan in plans.items():
            pytest_policy.advise(tip)
            common = os.fsdecode(
                git("rev-parse", "--path-format=absolute", "--git-common-dir").rstrip()
            )
            tree = git("rev-parse", f"{tip}^{{tree}}").decode().strip()
            passed = check_results.verified(common, tree)
            if plan.files or plan.audit:
                remaining = validate(tip, plan, passed, remaining)
        check_turns(data, argv[0], destination)
    except (OSError, subprocess.CalledProcessError, RuntimeError, ValueError) as exc:
        print(f"agent-guards pre-push failed: {exc}", file=sys.stderr)
        return 1
    own = commits.own_hook("pre-push", os.getcwd())
    if own:
        return subprocess.run([own, *argv], input=data, check=False).returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
