#!/usr/bin/python3
"""git pre-commit hook running the commit guards' checks on the content being committed.
Reads every staged file from the index git hands the hook (GIT_INDEX_FILE included),
fails the commit on a formatting or durable-comment finding, then runs the repo's own
pre-commit hook, which a system core.hooksPath would otherwise hide."""

import os
import subprocess
import sys

import commits
import durable_comments
import format_check

CHECKS = (format_check.verdict, durable_comments.verdict)


def findings(root):
    """Return (number of staged files, [reason]) for the index of the repo at root."""
    contents = commits.commit_contents(root, False, [])
    if not contents:
        return 0, []
    reasons = [found for check in CHECKS for found in [check(root, contents)] if found]
    return len(contents), reasons


def own_hook(root):
    """Return the repo's own executable pre-commit hook, else None."""
    common = commits.git(root, "rev-parse", "--git-common-dir", text=True)
    if not common:
        return None
    path = os.path.join(root, common.strip(), "hooks", "pre-commit")
    return path if os.path.isfile(path) and os.access(path, os.X_OK) else None


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    root = commits.toplevel(os.getcwd()) or os.getcwd()
    count, reasons = findings(root)
    if reasons:
        print("\n\n".join(reasons), file=sys.stderr)
        return 1
    if count:
        print(f"agent-guards pre-commit: {count} staged file(s) pass", file=sys.stderr)
    hook = own_hook(root)
    if hook is None:
        return 0
    return subprocess.run([hook, *argv], cwd=root, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
