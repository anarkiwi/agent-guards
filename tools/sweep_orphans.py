"""Inventory unregistered directories left in the linked checkout namespace."""

import os
from pathlib import Path

import worktree_prune as prune


def _registered(repo, root):
    ok, out, err = prune.git(repo, "worktree", "list", "--porcelain", "-z")
    if not ok:
        raise RuntimeError(prune.why(err))
    paths = [Path(field[9:]) for field in out.split("\0") if field.startswith("worktree ")]
    if not paths or paths[0] != repo:
        raise RuntimeError("cannot verify primary checkout")
    return {path.relative_to(root).parts[0] for path in paths if root in path.parents}


def _raise(error):
    raise error


def _contains_checkout(path):
    return any(
        ".git" in dirs or ".git" in files for _, dirs, files in os.walk(path, onerror=_raise)
    )


def discover(repo):
    """Emit report-only candidates, including repositories with no remaining links."""
    root = repo / ".claude/worktrees"
    if not root.is_dir() or root.resolve(strict=True) != root:
        return
    registered = _registered(repo, root)
    for path in sorted(root.iterdir()):
        if path.name in registered or path.is_symlink() or not path.is_dir():
            continue
        if not _contains_checkout(path):
            yield {
                "path": str(path),
                "branch": "",
                "head": "",
                "action": "orphan",
                "reason": "unregistered directory without a checkout marker",
            }
