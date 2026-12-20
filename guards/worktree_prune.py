#!/usr/bin/python3
"""SessionStart hook removing local branches and worktrees already merged upstream.
Fast-forwards the default branch to origin, then deletes each branch whose
changes the reference already holds, with its linked worktree. Progress goes
to stderr and a summary to stdout; the hook always exits 0."""

import json
import os
import shutil
import subprocess
import sys

import commits

TIMEOUT = 60
REMOTE = "origin"
FALLBACK_DEFAULT = "main"
SCRATCH_IDENT = {
    "GIT_AUTHOR_NAME": "worktree-prune",
    "GIT_AUTHOR_EMAIL": "worktree-prune@localhost",
    "GIT_COMMITTER_NAME": "worktree-prune",
    "GIT_COMMITTER_EMAIL": "worktree-prune@localhost",
}


def git(repo, *args, env=None):
    """Run git in repo without prompting; return (ok, stdout, stderr), stripped."""
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    full_env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    try:
        proc = subprocess.run(
            ("git", "-C", str(repo)) + args,
            capture_output=True,
            check=False,
            text=True,
            timeout=TIMEOUT,
            stdin=subprocess.DEVNULL,
            env=full_env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "", str(exc)
    return proc.returncode == 0, proc.stdout.strip(), proc.stderr.strip()


def progress(message):
    print(message, file=sys.stderr, flush=True)


def why(stderr):
    """The last line of a git error, for a one-line report."""
    lines = [line for line in stderr.splitlines() if line.strip()]
    return lines[-1].strip() if lines else "git failed"


def worktrees(repo):
    """Parse `git worktree list --porcelain` into dicts keyed by attribute."""
    ok, out, _ = git(repo, "worktree", "list", "--porcelain")
    if not ok or not out:
        return []
    records = []
    for block in out.split("\n\n"):
        record = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            record[key] = value
        if "worktree" in record:
            records.append(record)
    return records


def default_branch(repo):
    ok, out, _ = git(repo, "symbolic-ref", "--short", f"refs/remotes/{REMOTE}/HEAD")
    return out.removeprefix(f"{REMOTE}/") if ok and out else FALLBACK_DEFAULT


def rev(repo, ref, kind="commit"):
    ok, out, _ = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{{kind}}}")
    return out if ok else None


def is_ancestor(repo, older, newer):
    return git(repo, "merge-base", "--is-ancestor", older, newer)[0]


def update_default(repo, default, reference, checkouts):
    """Fast-forward the local default branch to reference; return a report line."""
    old, new = rev(repo, f"refs/heads/{default}"), rev(repo, reference)
    if old is None:
        return f"{default}: no local branch to update"
    if old == new:
        return f"{default}: up to date with {reference}"
    if not is_ancestor(repo, old, new):
        state = "ahead of" if is_ancestor(repo, new, old) else "diverged from"
        return f"{default}: not updated, {state} {reference}"
    holder = checkouts.get(default)
    if holder is not None:
        ok, _, err = git(holder["worktree"], "merge", "--ff-only", "--quiet", reference)
    else:
        ok, _, err = git(repo, "update-ref", f"refs/heads/{default}", new, old)
    if not ok:
        return f"{default}: fast-forward to {reference} failed: {why(err)}"
    return f"{default}: updated {old[:12]} -> {new[:12]}"


def never_advanced(repo, branch):
    ok, out, _ = git(repo, "reflog", "show", "--format=%H", f"refs/heads/{branch}")
    return ok and len(out.split()) <= 1


def squash_merged(repo, tip, reference):
    """Whether reference holds the branch's net change as one patch-equivalent commit."""
    ok, base, _ = git(repo, "merge-base", reference, tip)
    if not ok:
        return False
    tree = rev(repo, tip, "tree")
    if tree is None or tree == rev(repo, base, "tree"):
        return False
    ok, temp, _ = git(repo, "commit-tree", tree, "-p", base, "-m", "x", env=SCRATCH_IDENT)
    if not ok:
        return False
    ok, out, _ = git(repo, "cherry", reference, temp)
    return ok and out.startswith("-")


def verdict(repo, branch, reference):
    """Return None if branch is merged into reference, else why it is kept."""
    tip = rev(repo, f"refs/heads/{branch}")
    if tip is None:
        return "tip unreadable"
    if is_ancestor(repo, tip, reference):
        if never_advanced(repo, branch):
            return "no commits since it was created"
        return None
    if squash_merged(repo, tip, reference):
        return None
    return f"not merged into {reference}"


def remove_worktree(repo, path):
    """Remove a linked worktree with all its files; return an error or None."""
    ok, _, err = git(repo, "worktree", "remove", "--force", "--force", path)
    if os.path.lexists(path):
        shutil.rmtree(path, ignore_errors=True)
        git(repo, "worktree", "prune")
    if os.path.lexists(path):
        return why(err) if not ok else "directory survived removal"
    return None


def prune_branch(repo, branch, record):
    """Delete a merged branch and its worktree; return (action, error or None)."""
    if record is not None:
        error = remove_worktree(repo, record["worktree"])
        if error:
            return "worktree removal failed", error
    ok, _, err = git(repo, "branch", "-D", branch)
    if not ok:
        return "branch deletion failed", why(err)
    where = f"worktree {record['worktree']}" if record is not None else "no worktree"
    return f"removed ({where})", None


def protection(record, protected):
    if record is None:
        return None
    if record["worktree"] in protected:
        return "checked out in the session's or the main worktree"
    if "locked" in record:
        return "worktree locked"
    return None


def resolve_reference(repo, default, report):
    """Fetch origin when present and return the ref branches are judged against."""
    if REMOTE not in git(repo, "remote")[1].split():
        report.append(f"no {REMOTE} remote: judging against local {default}")
        return default if rev(repo, default) else None
    progress(f"fetching {REMOTE}")
    ok, _, err = git(repo, "fetch", "--prune", "--quiet", REMOTE)
    if not ok:
        report.append(f"fetch {REMOTE} failed: {why(err)}")
    reference = f"{REMOTE}/{default}"
    return reference if rev(repo, reference) else None


def protected_worktrees(project, root, records):
    """Paths of the main worktree and the worktree holding project."""
    ok, top, _ = git(project, "rev-parse", "--show-toplevel")
    real = {os.path.realpath(root)} | ({os.path.realpath(top)} if ok else set())
    return {r["worktree"] for r in records if os.path.realpath(r["worktree"]) in real}


def judge(repo, branch, reference, record, protected):
    """Prune branch if merged and unprotected; return its report line."""
    reason = protection(record, protected) or verdict(repo, branch, reference)
    if reason is not None:
        return f"{branch}: kept, {reason}"
    action, error = prune_branch(repo, branch, record)
    return f"{branch}: {action}" + (f": {error}" if error else "")


def prune(project, only=None):
    """Run every step for the repo holding project, judging only the branches named in
    only when it is given; return the summary lines."""
    records = worktrees(project)
    if not records:
        return []
    root = records[0]["worktree"]
    report = []
    default = default_branch(root)
    reference = resolve_reference(root, default, report)
    if reference is None:
        report.append(f"cannot resolve the default branch {default}: nothing pruned")
        return report
    checkouts = {r["branch"].removeprefix("refs/heads/"): r for r in records if r.get("branch")}
    if reference != default:
        report.append(update_default(root, default, reference, checkouts))
        progress(report[-1])
    protected = protected_worktrees(project, root, records)
    out = git(root, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/")[1]
    branches = [b for b in out.splitlines() if b and b != default and (only is None or b in only)]
    for i, branch in enumerate(branches, 1):
        line = judge(root, branch, reference, checkouts.get(branch), protected)
        progress(f"[{i}/{len(branches)}] {line}")
        report.append(line)
    git(root, "worktree", "prune")
    return report


def main():
    try:
        event = json.load(sys.stdin)
    except (ValueError, OSError, AttributeError):
        event = None
    project = commits.project_dir(event)
    if not os.path.isdir(project):
        return 0
    try:
        report = prune(project)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        report = [f"aborted: {exc!r}"]
    if report:
        print("worktree-prune:\n" + "\n".join(f"  {line}" for line in report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
