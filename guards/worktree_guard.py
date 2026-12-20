#!/usr/bin/python3
"""PreToolUse guard denying a git worktree placed outside the repo it belongs to.
A session repo worktree stays in the session repo's main worktree; another repo's
stays in that repo's main worktree, under SCRATCH (or, for a throwaway repo, the temp
directory) and outside the session repo. A session started outside any repo is
unconstrained."""

import json
import os
import sys
import tempfile

import commits

# Options of `git worktree add` and `move` consuming the following token.
VALUE_OPTS = frozenset({"-b", "-B", "--reason"})
# Index, among a subcommand's positionals, of the path that receives the worktree.
TARGET = {"add": 0, "move": 1}
SUGGEST = ".claude/worktrees"
SCRATCH = "/scratch"
UNKNOWN = "nowhere it can be checked: use literal paths for cd, git -C and the worktree"


def worktree_target(segment, cwd):
    """Return (repo dir, target path) for a `git worktree add|move` segment, else None."""
    found = commits.git_invocation(segment, cwd)
    if found is None or found[1][:1] != ["worktree"] or len(found[1]) < 2:
        return None
    repo, (_, action, *args), _ = found
    if action not in TARGET:
        return None
    positional, j, literal = [], 0, False
    while j < len(args):
        token, j = args[j], j + 1
        if literal or not token.startswith("-") or token == "-":
            positional.append(token)
        elif token == "--":
            literal = True
        elif token in VALUE_OPTS:
            j += 1
    index = TARGET[action]
    if len(positional) <= index:
        return None
    return repo, commits.follow(repo, positional[index])


def main_root(path):
    """Return the main worktree of the repo holding path, else None."""
    listing = commits.git(path, "worktree", "list", "--porcelain", text=True)
    return listing.split("\n", 1)[0].removeprefix("worktree ") if listing else None


def suggestion(root, other, target):
    """Return None if target is an allowed worktree path, else where it belongs."""
    if other is None or os.path.realpath(other) == os.path.realpath(root):
        return None if commits.contains(root, target) else f"under {root}/{SUGGEST}/<branch>"
    temp = tempfile.gettempdir()
    if not commits.contains(SCRATCH, other) and not commits.contains(temp, other):
        return f"nowhere: {other} is not under {SCRATCH} or {temp}"
    if commits.contains(root, other):
        return f"nowhere: {other} is inside the session's repo"
    if commits.contains(other, target) and not commits.contains(root, target):
        return None
    return f"under {other}/{SUGGEST}/<branch>"


def violations(event, root):
    """Yield (command, target, suggestion) for each worktree the payload misplaces."""
    roots = {}
    for cwd, segment in commits.commands(event, strict=True):
        found = worktree_target(segment, cwd)
        if found is None:
            continue
        repo, target = found
        if repo is None or target is None:
            yield " ".join(segment), "?", UNKNOWN
            continue
        if repo not in roots:
            roots[repo] = main_root(repo)
        place = suggestion(root, roots[repo], target)
        if place is not None:
            yield " ".join(segment), target, place


def main():
    event = commits.payload()
    if not event:
        return 0
    root = main_root(commits.project_dir(event))
    if not root:
        return 0
    found = list(violations(event, root))
    if found:
        lines = "\n".join(
            f"  {cmd}  ->  {target}\n    place it {place}" for cmd, target, place in found
        )
        print(
            json.dumps(
                commits.deny(
                    f"Blocked: worktrees must live inside the session's repo ({root}); "
                    f"another repo's inside its own checkout under {SCRATCH}, never "
                    f"inside the session's repo.\n{lines}\n"
                    "Keep that directory gitignored."
                )
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
