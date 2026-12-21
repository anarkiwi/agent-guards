#!/usr/bin/python3
"""Check the Cargo workspaces affected by outgoing branch updates."""

from collections import defaultdict
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import commits
from ref_transaction import git, GitError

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


def paths(tip, old, remote):
    """Compare existing branches directly and new branches against local remote refs."""
    patterns = [f":(glob)**/{name}" for name in INPUTS]
    if old.strip("0") and commits.git(".", "cat-file", "-e", old) is not None:
        raw = git("diff", "--name-only", "--no-renames", "-z", old, tip, "--", *patterns)
    elif not old.strip("0") and git("for-each-ref", "--count=1", f"refs/remotes/{remote}/"):
        raw = git(
            "log",
            "--format=",
            "--name-only",
            "--no-renames",
            "-z",
            "--diff-merges=first-parent",
            tip,
            "--not",
            f"--remotes={remote}",
            "--",
            *patterns,
        )
    else:
        empty = git("hash-object", "-t", "tree", "--stdin", data=b"").strip().decode()
        raw = git("diff", "--name-only", "-z", empty, tip, "--", *patterns)
    for name in raw.split(b"\0"):
        if name:
            yield Path(os.fsdecode(name))


def updates(data, remote):
    plans = defaultdict(set)
    for line in data.decode(errors="surrogateescape").splitlines():
        _, tip, destination, old = line.split()
        if destination.startswith("refs/heads/") and tip.strip("0"):
            plans[tip].update(paths(tip, old, remote))
    return plans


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


def validate(tip, changes):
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
        for workspace in workspaces(root, changes, env):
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


def main(argv=None, data=None):
    argv = sys.argv[1:] if argv is None else argv
    data = sys.stdin.buffer.read() if data is None else data
    try:
        for tip, changes in updates(data, argv[0]).items():
            if changes:
                validate(tip, changes)
    except (OSError, subprocess.CalledProcessError, GitError, ValueError) as exc:
        print(f"agent-guards pre-push failed: {exc}", file=sys.stderr)
        return 1
    own = commits.own_hook("pre-push", os.getcwd())
    if own:
        return subprocess.run([own, *argv], input=data, check=False).returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
