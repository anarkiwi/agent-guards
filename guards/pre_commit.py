#!/usr/bin/python3
"""git pre-commit hook running the commit guards' checks on the content being committed.
Reads every staged file from the index git hands the hook (GIT_INDEX_FILE included),
fails the commit on a formatting, precision or durable-comment finding, then runs the repo's own
pre-commit hook, which a system core.hooksPath would otherwise hide."""

import os
import subprocess
import sys

import commits
import durable_comments
import format_check
import ref_transaction

CHECKS = (format_check.verdict, durable_comments.verdict)
HOOK = "pre-commit"


def merging(root, hook):
    """Return the other parents of the merge being committed, if any: MERGE_HEAD for a
    commit concluding a merge, the merged commits named by GIT_REFLOG_ACTION for
    pre-merge-commit, which runs before git writes MERGE_HEAD."""
    if hook == HOOK:
        path = commits.git(root, "rev-parse", "--git-path", "MERGE_HEAD", text=True) or ""
        try:
            with open(os.path.join(root, path.strip()), encoding="utf-8") as handle:
                return handle.read().split()
        except OSError:
            return []
    words = os.environ.get("GIT_REFLOG_ACTION", "").split()[1:]
    names = [word for word in words if not word.startswith("-")] or ["FETCH_HEAD"]
    found = []
    for name in names:
        oid = commits.git(root, "rev-parse", "-q", "--verify", f"{name}^{{commit}}", text=True)
        if oid:
            found.append(oid.strip())
    return found


def from_merged(root, paths, parents):
    """Return the paths whose staged content equals their content in one of parents."""
    same = set()
    for parent in parents:
        differ = commits.git(
            root, "diff", "--cached", "--name-only", "-z", "--no-renames", parent, text=True
        )
        if differ is not None:
            same |= set(paths) - set(differ.split("\0"))
    return same


def findings(root, hook=HOOK):
    """Return (number of staged files, [reason]) for the index of the repo at root. Files a
    merge takes unchanged from a merged parent are not checked: that work is not new."""
    contents = commits.commit_contents(root, False, [])
    parents = merging(root, hook) if contents else []
    for path in from_merged(root, contents, parents):
        del contents[path]
    if not contents:
        return 0, []
    reasons = [found for check in CHECKS for found in [check(root, contents)] if found]
    if any(path.endswith(".py") for path in contents):
        if commits.git(root, "rev-parse", "--verify", "--quiet", "HEAD"):
            parents.append("HEAD")
        reasons.extend(ref_transaction.precision_findings(root, contents, parents))
    return len(contents), reasons


def main(argv=None, hook=HOOK):
    argv = sys.argv[1:] if argv is None else argv
    root = commits.toplevel(os.getcwd()) or os.getcwd()
    count, reasons = findings(root, hook)
    if reasons:
        print("\n\n".join(reasons), file=sys.stderr)
        return 1
    if count:
        print(f"agent-guards {hook}: {count} staged file(s) pass", file=sys.stderr)
    own = commits.own_hook(hook, root)
    if own is None:
        return 0
    return subprocess.run([own, *argv], cwd=root, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
