"""Retire verified linked worktrees while holding the caller's repository lock."""

import os
from pathlib import Path

import worktree_prune as prune

OPERATIONS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "REBASE_HEAD",
    "BISECT_START",
    "rebase-apply",
    "rebase-merge",
    "sequencer",
    "index.lock",
    "HEAD.lock",
    "locked",
)


def git(repo, *args):
    ok, out, err = prune.git(repo, "--no-optional-locks", *args)
    if not ok:
        raise RuntimeError(prune.why(err))
    return out


def _records(repo):
    records = prune.worktrees(repo)
    if not records or records[0]["worktree"] != str(repo):
        raise RuntimeError("cannot verify primary checkout")
    return records[1:]


def _inside(path, root):
    return (
        path != root
        and path.is_relative_to(root)
        and path.resolve(strict=True) == path
        and path.stat().st_uid == os.geteuid()
    )


def _raise(error):
    raise error


def _obstacle(path):
    if not os.access(path.parent, os.W_OK | os.X_OK):
        return "worktree parent not writable"
    for folder, dirs, files in os.walk(path, onerror=_raise):
        if not os.access(folder, os.W_OK | os.X_OK):
            return "worktree directory not writable"
        if ".git" in dirs or (folder != str(path) and ".git" in files):
            return "nested checkout"
    return None


def _protect(repo, root, record, default):
    ref = record.get("branch", "")
    if not ref.startswith("refs/heads/") or "detached" in record:
        return "detached"
    branch = ref.removeprefix("refs/heads/")
    if branch in {"main", "master", default}:
        return "protected branch"
    if "locked" in record or "prunable" in record:
        return "locked or stale registration"
    path = Path(record["worktree"])
    if repo.is_relative_to(path) or not _inside(path, root) or (path / ".git").is_symlink():
        return "unsafe worktree path"
    history = git(repo, "reflog", "show", "-2", "--format=%H", ref).splitlines()
    if len(history) < 2 or history[0] != record.get("HEAD"):
        return "no verified branch advancement"
    return None


def _changed(repo, path, record):
    admin = Path(git(path, "rev-parse", "--absolute-git-dir"))
    if admin.parent != repo / ".git/worktrees" or admin.resolve(strict=True) != admin:
        return "foreign worktree"
    if any((admin / name).exists() for name in OPERATIONS):
        return "operation in progress"
    if any(
        entry.startswith("S ") or entry[:1].islower()
        for entry in git(path, "ls-files", "-v", "-z").split("\0")
    ):
        return "hidden index entries"
    if git(
        path,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain",
        "-uno",
        "--ignore-submodules=untracked",
    ):
        return "tracked changes"
    if (
        git(path, "symbolic-ref", "HEAD") != record["branch"]
        or git(path, "rev-parse", "HEAD") != record["HEAD"]
        or record not in _records(repo)
    ):
        return "worktree changed"
    return None


def _retire(repo, record):
    path = record["worktree"]
    ref = record["branch"]
    git(repo, "worktree", "remove", "--force", "--", path)
    if os.path.lexists(path) or any(
        row["worktree"] == path or row.get("branch") == ref for row in _records(repo)
    ):
        raise RuntimeError("worktree or checkout still present")
    git(repo, "update-ref", "--no-deref", "-d", ref, record["HEAD"])
    if git(repo, "for-each-ref", "--format=%(refname)", ref):
        raise RuntimeError("branch still present")


def sweep(repo, root, apply, check, busy):
    """Yield one JSON-ready result per worktree. check returns a reason to keep or None."""
    if not _inside(repo, root) or (repo / ".git").is_symlink():
        raise ValueError("unsafe repository path")
    default = prune.default_branch(repo)
    for record in _records(repo):
        path = Path(record["worktree"])
        branch = record.get("branch", "").removeprefix("refs/heads/")
        head = record.get("HEAD", "")
        action = "kept"
        try:
            reason = _protect(repo, root, record, default)
            if not reason:
                reason = check(branch, head)
            if not reason:
                reason = (
                    ("busy" if busy(path) else None)
                    or _obstacle(path)
                    or _changed(repo, path, record)
                )
            if not reason:
                action = "eligible"
                if apply:
                    _retire(repo, record)
                    action = "removed"
                reason = "merged"
        except (OSError, RuntimeError, ValueError) as exc:
            action, reason = "error", str(exc)
        yield {
            "path": str(path),
            "branch": branch,
            "head": head,
            "action": action,
            "reason": reason,
        }


def idle_checkout(repo, tree, row, busy):
    record = next((r for r in _records(repo) if r["worktree"] == str(tree)), {})
    return (
        record.get("HEAD") == row["head"]
        and record.get("branch") == "refs/heads/" + row["branch"]
        and "locked" not in record
        and "prunable" not in record
        and not busy(tree)
        and not _obstacle(tree)
        and not _changed(repo, tree, record)
    )
