"""Inventory generated directories and expire only ignored, reproducible outputs."""

import os
from pathlib import Path

import sweep_repo

MARKERS = {
    "target": "CACHEDIR.TAG",
    "out/target": "CACHEDIR.TAG",
    "out/cargo-target": "CACHEDIR.TAG",
    "out/target-release": "CACHEDIR.TAG",
    ".venv": "pyvenv.cfg",
    "out/venv": "pyvenv.cfg",
    ".agent-tmp": ".agent-guards-owned",
}


def _marked(tag):
    if tag.is_symlink() or not tag.is_file():
        return False
    with tag.open("rb") as handle:
        if tag.name == "CACHEDIR.TAG":
            return handle.read(43) == b"Signature: 8a477f597d28d172789f06886806bc55"
        if tag.name == "pyvenv.cfg":
            return any(line.startswith(b"home = ") for line in handle.read(4096).splitlines())
        return handle.read(4) == b"v1\n"


def candidates(tree):
    for name, marker in MARKERS.items():
        path = tree / name
        if path.is_dir() and path.resolve() == path and path.stat().st_uid == os.getuid():
            yield path, _marked(path / marker)


def _ignored(tree, name):
    return sweep_repo.prune.git(tree, "check-ignore", "--", name + "/")[0] and not sweep_repo.git(
        tree, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", name
    )


def inspect_tree(repo, row, args, busy, usage):
    tree = Path(row["path"])
    if not tree.is_relative_to(args.root) or tree.resolve() != tree or not tree.is_dir():
        return
    items = {}
    for path, marked in candidates(tree):
        name = str(path.relative_to(tree))
        items[name] = {"marked": marked, "action": "kept"}
        if args.inventory:
            items[name].update(usage(path))
    row["artifacts"] = items
    if not items or not args.expire_artifacts or row["reason"] not in {"open PR", "unmerged"}:
        return
    if not sweep_repo.idle_checkout(repo, tree, row, busy):
        return
    for path, marked in candidates(tree):
        name = str(path.relative_to(tree))
        if marked and name in items and items[name]["marked"] and _ignored(tree, name):
            items[name]["action"] = "eligible"
            if args.apply:
                sweep_repo.git(tree, "clean", "-fdX", "--", name + "/")
                if os.path.lexists(path):
                    raise RuntimeError(f"partial artifact cleanup: {path}")
                items[name]["action"] = "removed"
