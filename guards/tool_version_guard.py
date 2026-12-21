#!/usr/bin/python3
"""PreToolUse guard denying a black or pylint run inside a git repo when the local version
is not the one CI runs over the paths it targets, so a check passing here passes in CI."""

import os
import sys

import ci_versions
import commits

SKIP = frozenset({"--version", "-V", "--help", "-h"})


def targets(args, cwd):
    """Yield the path each operand names, cut back to its nearest existing ancestor so a
    glob or a generated name still lands in the right directory; cwd when there is none."""
    for operand in [a for a in args if not a.startswith("-")] or ["."]:
        path = commits.resolve(cwd, operand)
        while not os.path.exists(path) and path != os.path.dirname(path):
            path = os.path.dirname(path)
        yield path


def scopes(path, tool):
    """Yield (root, repo-relative path) for path and each directory inside it that CI runs
    tool over, when path lies in a git repo."""
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    root = commits.toplevel(folder)
    if root is None:
        return
    here = ci_versions.relative(os.path.relpath(os.path.realpath(path), os.path.realpath(root)))
    yield root, here
    if os.path.isdir(path):
        for directory in ci_versions.directories(root, tool):
            if directory != here and (not here or directory.startswith(here + "/")):
                yield root, directory


def violations(event):
    """Yield (tool, repo-relative path, Mismatch) for each tool run the payload would make
    with a version other than CI's. A run after the same command installs the tool is not
    judged: what it runs is not known yet."""
    installing = set()
    for cwd, segment in commits.commands(event, strict=True):
        run = commits.unwrap(segment)
        for path in run.chdir:
            cwd = commits.follow(cwd, path)
        if cwd is None or not run.argv:
            continue
        installing |= set(ci_versions.installs(run.argv, cwd))
        tool = ci_versions.runs(run.argv)
        if tool not in ci_versions.TOOLS or tool in installing:
            continue
        args = ci_versions.program(run.argv)[1]
        if SKIP & set(args):
            continue
        command = run.argv[: len(run.argv) - len(args)]
        if "/" in command[0]:
            command[0] = commits.resolve(cwd, command[0])
        for path in targets(args, cwd):
            for root, where in scopes(path, tool):
                found = ci_versions.mismatch(root, where, tool, tuple(command))
                if found:
                    yield tool, where, found


def explain(found):
    lines = "\n".join(
        f"  {tool} over {where or '.'}: {stale.complaint}\n    fix: {stale.fix}"
        for tool, where, stale in found
    )
    return (
        "Blocked: the local tool is not the version CI runs, so a result here may not "
        f"hold in CI:\n{lines}\n"
        "Install the version CI runs (in a venv where the system one differs) and run "
        "it over each CI directory on its own when they differ."
    )


def main():
    return commits.deny_found(list(dict.fromkeys(violations(commits.payload()))), explain)


if __name__ == "__main__":
    sys.exit(main())
