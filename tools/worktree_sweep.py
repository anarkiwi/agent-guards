"""Scheduled owner-scoped worktree maintenance and JSON inventory."""

import argparse
import collections
import fcntl
import json
import os
import sys
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent / "guards"))
import sweep_artifacts  # pylint: disable=wrong-import-position
import sweep_orphans  # pylint: disable=wrong-import-position
import sweep_github  # pylint: disable=wrong-import-position
import sweep_repo  # pylint: disable=wrong-import-position


def repositories(root, inventory=False):
    """Stop at primary checkouts. Linked checkouts are found through their common repo."""
    for folder, dirs, files in os.walk(root):
        repo = Path(folder)
        if ".git" in dirs or ".git" in files:
            dirs.clear()
            if not (repo / ".git").is_dir() or (repo / ".git").is_symlink():
                continue
            if repo.stat().st_uid == os.getuid() and (
                (repo / ".git/worktrees").is_dir()
                or (inventory and (repo / ".claude/worktrees").is_dir())
            ):
                yield repo
        elif len(repo.relative_to(root).parts) >= 4:
            dirs.clear()
        else:
            dirs[:] = [d for d in dirs if not d.startswith(".")]


def _raise(error):
    raise error


def usage(path, opened=()):
    """Count allocated blocks once per inode, including externally linked bytes separately."""
    links = {}
    total = shared = latest = 0
    active = False
    for folder, dirs, files in os.walk(path, onerror=_raise):
        for name in ["", *files, *(d for d in dirs if os.path.islink(os.path.join(folder, d)))]:
            info = os.lstat(os.path.join(folder, name))
            latest = max(latest, info.st_mtime)
            active |= info.st_ino in opened
            if name and info.st_nlink > 1:
                key = (info.st_dev, info.st_ino)
                if key in links:
                    links[key][0] -= 1
                    continue
                links[key] = [info.st_nlink - 1, info.st_blocks]
            total += info.st_blocks
    shared = sum(blocks for remaining, blocks in links.values() if remaining)
    return {
        "allocated": total * 512,
        "exclusive": (total - shared) * 512,
        "latest": latest,
        "active": active,
    }


def aged(check, previous, current, hours):
    """Require two observations for ancestry without a GitHub merge time."""

    def verify(branch, head):
        reason = check(branch, head)
        if reason != "ancestor":
            return reason
        key = branch + ":" + head
        now = time.time()
        current[key] = previous.get(key, now)
        return "recent ancestry" if now - current[key] < hours * 3600 else None

    return verify


def _inspect(repo, args, busy):
    state = args.state / str(repo.relative_to(args.root))
    state.mkdir(parents=True, exist_ok=True)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = state / "ancestry.json"
        if args.inventory:
            yield from sweep_orphans.discover(repo)
        if not (repo / ".git/worktrees").is_dir():
            return
        old = json.loads(path.read_text()) if path.exists() else {}
        new = {}
        check = aged(sweep_github.checker(repo, args.hours), old, new, args.hours)
        for row in sweep_repo.sweep(repo, args.root, args.apply, check, busy):
            if (args.inventory or args.expire_artifacts) and row["action"] == "kept":
                try:
                    sweep_artifacts.inspect_tree(repo, row, args, busy, usage)
                except (OSError, RuntimeError, ValueError) as exc:
                    row.update(action="error", reason=str(exc))
            yield row
        if args.apply:
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(new))
            temp.replace(path)


def snapshot(args):
    lines = args.activity.read_text().splitlines()
    if not lines or lines[-1] != "complete" or time.time() - args.activity.stat().st_mtime > 3600:
        raise ValueError("missing or stale activity snapshot")
    opened = {int(x) for x in lines if x.isdecimal()}
    paths = [Path(x) for x in lines if x.startswith("/")]

    def busy(path):
        if any(
            p.is_relative_to(path) or (p.is_relative_to(args.root) and path.is_relative_to(p))
            for p in paths
        ):
            return True
        info = usage(path, opened)
        return info["active"] or info["latest"] > time.time() - args.hours * 3600

    return busy


def report(args, repo, row):
    path = Path(row["path"])
    if args.inventory and row["action"] != "removed" and path.is_relative_to(args.root):
        if path.resolve() == path and path.is_dir():
            try:
                row.update(usage(path))
            except OSError as exc:
                row["size_error"] = str(exc)
    print(json.dumps(dict(row, repo=str(repo))), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--activity", required=True, type=Path)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--inventory", action="store_true")
    parser.add_argument("--expire-artifacts", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if os.getuid() == 0 or args.hours < 24 or args.root.resolve(strict=True) != args.root:
        parser.error("run as owner with canonical root and at least 24 hours retention")
    busy = snapshot(args)
    start = time.monotonic()
    repos = sorted(repositories(args.root, args.inventory))
    counts = collections.Counter()
    for i, repo in enumerate(repos, 1):
        print(f"[{i}/{len(repos)}] {repo} {time.monotonic()-start:.1f}s", file=sys.stderr)
        try:
            for row in _inspect(repo, args, busy):
                report(args, repo, row)
                counts[row["action"]] += 1
                if row["reason"].startswith("verification failed"):
                    counts["unverified"] += 1
        except (OSError, ValueError, RuntimeError) as exc:
            print(json.dumps({"repo": str(repo), "action": "error", "reason": str(exc)}))
            counts["error"] += 1
    print(f"{args.root}: {dict(counts)}", file=sys.stderr)
    return int(bool(counts["error"] or counts["unverified"]))


if __name__ == "__main__":
    sys.exit(main())
