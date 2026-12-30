#!/usr/bin/python3
"""git reference-transaction hook: the authoritative commit check, run for every ref update.
In the prepared state it aborts a transaction that moves a branch or HEAD onto commits no
existing ref reaches when the files they change fail the commit guards' checks, so neither
--no-verify nor plumbing such as commit-tree and update-ref skips them."""

import os
import re
import subprocess
import sys

import commits
import precision_check

OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# Per-commit checks up to this many new commits; past it, each tip's net change is checked.
MAX_COMMITS = 64
FILE_MODES = frozenset({"100644", "100755"})
STATE = "prepared"
FOOTER = (
    "The ref update was refused by the agent-guards reference-transaction hook, which "
    "checks every commit a branch or HEAD moves onto; --no-verify does not skip it. Fix "
    "the files, then commit again (amend or rebase to replace a commit already made)."
)


class GitError(RuntimeError):
    """A git command the check depends on failed."""


def git(*args, data=None):
    """Run the real git in the hook's directory and return stdout bytes; raise GitError."""
    proc = subprocess.run((commits.GIT, *args), input=data, capture_output=True, check=False)
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"git {' '.join(args[:2])} failed: {detail}")
    return proc.stdout


def watched(ref):
    """True for the refs whose commits are checked: branches and HEAD."""
    return ref == "HEAD" or ref.startswith("refs/heads/")


def tips(text):
    """Return the new object ids the transaction gives branches or HEAD, in order."""
    found = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3 or not watched(parts[2]):
            continue
        new = parts[1]
        if OID.fullmatch(new) and new.strip("0") and new not in found:
            found.append(new)
    return found


def introduced(new_tips):
    """Return [(commit, [parents])] for the commits new_tips reach that no ref reaches yet.
    refs/stash does not count as reaching a commit, so stashed content is checked too. A
    HEAD that does not resolve yet, as in a worktree being created, reaches nothing."""
    args = ("--parents", "--ignore-missing", *new_tips, "--not", "--exclude=refs/stash", "--all")
    out = git("rev-list", *args).decode()
    return [(line.split()[0], line.split()[1:]) for line in out.splitlines() if line]


def _entries(raw):
    """Parse `diff-tree -r -z` raw output into {path: (mode, blob)} of added or changed files."""
    fields = raw.split(b"\0")
    entries = {}
    for meta, path in zip(fields[0::2], fields[1::2]):
        parts = meta.decode().lstrip(":").split()
        if len(parts) == 5 and parts[4][:1] != "D":
            entries[path.decode("utf-8", "surrogateescape")] = (parts[1], parts[3])
    return entries


def _tree(commit, root=".", paths=()):
    """Return {path: (mode, blob)} for every file in commit's tree."""
    entries = {}
    raw = git(
        "-C",
        root,
        "--literal-pathspecs",
        "ls-tree",
        "-r",
        "-z",
        "--full-tree",
        commit,
        "--",
        *paths,
    )
    for record in raw.split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            mode, _, blob = meta.decode().split()
            entries[path.decode("utf-8", "surrogateescape")] = (mode, blob)
    return entries


def changed(commit, bases):
    """Return {path: blob} for the regular files whose content in commit differs from every
    one of bases (all of commit's files when there are none), so a clean merge of work
    already checked adds nothing."""
    if not bases:
        entries = _tree(commit)
    else:
        entries = None
        for base in bases:
            diff = _entries(git("diff-tree", "-r", "-z", "--no-renames", base, commit))
            entries = diff if entries is None else {p: e for p, e in entries.items() if p in diff}
    return {path: blob for path, (mode, blob) in entries.items() if mode in FILE_MODES}


def read_blobs(blobs, root="."):
    """Return {blob: bytes} for the given blob ids, read with one cat-file process."""
    blobs = list(dict.fromkeys(blobs))
    if not blobs:
        return {}
    out = git("-C", root, "cat-file", "--batch", data="".join(f"{b}\n" for b in blobs).encode())
    contents, pos = {}, 0
    for blob in blobs:
        end = out.index(b"\n", pos)
        header = out[pos:end].split()
        size = int(header[2])
        contents[blob] = out[end + 1 : end + 1 + size]
        pos = end + 2 + size
    return contents


def precision_findings(root, contents, bases):
    """Compare changed Python files to their prior blobs in one batch."""
    paths = [path for path in contents if path.endswith(".py")]
    if not paths:
        return []
    trees = [_tree(base, root, paths) for base in bases]
    old = {
        path: [tree[path][1] for tree in trees if path in tree and tree[path][0] in FILE_MODES]
        for path in paths
    }
    blobs = read_blobs((oid for ids in old.values() for oid in ids), root)
    errors = []
    for path, ids in old.items():
        previous = [blobs[oid] for oid in ids] or [b""]
        errors.extend(precision_check.check(path, previous[0], contents[path], *previous[1:]))
    return errors


def units(new):
    """Return [(commit, bases)] to check: each new commit against its parents, or, past
    MAX_COMMITS, each tip of the new history against the commits it grew from."""
    if len(new) <= MAX_COMMITS:
        return list(reversed(new))
    inside = {commit for commit, _ in new}
    boundary = sorted({p for _, parents in new for p in parents if p not in inside})
    reached = {p for _, parents in new for p in parents}
    return [(commit, boundary) for commit, _ in new if commit not in reached]


def wanted_check():
    """Import the checks on first use, so a transaction with nothing new stays cheap."""
    import durable_comments  # pylint: disable=import-outside-toplevel
    import format_check  # pylint: disable=import-outside-toplevel

    def wanted(path):
        return format_check.formattable(path) or durable_comments.wanted(path)

    def check(root, contents):
        found = [v(root, contents) for v in (format_check.verdict, durable_comments.verdict)]
        return [reason for reason in found if reason]

    return wanted, check


def subject(commit):
    try:
        return git("log", "-1", "--format=%s", commit).decode("utf-8", "replace").strip()
    except GitError:
        return ""


def check_unit(unit, root, seen, checks):
    """Return the reason commit fails, else None. Checks the files whose content differs
    from every one of bases, rechecking Python blobs against each new baseline."""
    (commit, bases), (wanted, check) = unit, checks
    files = {
        path: blob
        for path, blob in changed(commit, bases).items()
        if path.endswith(".py") or ((path, blob) not in seen and wanted(path))
    }
    seen.update(files.items())
    data = read_blobs(files.values())
    contents = {path: data[blob] for path, blob in files.items()}
    found = check(root, contents) + precision_findings(root, contents, bases)
    return f"commit {commit[:12]} {subject(commit)}:\n" + "\n".join(found) if found else None


def findings(text, cwd):
    """Return the reasons the transaction described by the hook's stdin must be refused."""
    new_tips = tips(text)
    if not new_tips:
        return []
    try:
        new = introduced(new_tips)
        if not new:
            return []
        plan = units(new)
        root, checks, seen, reasons = commits.toplevel(cwd) or cwd, wanted_check(), set(), []
        for done, unit in enumerate(plan, 1):
            reasons += [r for r in [check_unit(unit, root, seen, checks)] if r]
            if len(plan) > 1:
                print(f"agent-guards: checked commit {done}/{len(plan)}", file=sys.stderr)
    except (GitError, ValueError, IndexError) as exc:
        return [f"agent-guards could not check the commits of this ref update: {exc}"]
    if len(new) > MAX_COMMITS and reasons:
        reasons.insert(0, f"{len(new)} new commits: checked the net change of each tip.")
    return reasons


def main(argv=None, data=None):
    argv = sys.argv[1:] if argv is None else argv
    data = sys.stdin.buffer.read() if data is None else data
    cwd = os.getcwd()
    if argv[:1] == [STATE]:
        reasons = findings(data.decode("utf-8", "replace"), cwd)
        if reasons:
            print("\n\n".join(reasons + [FOOTER]), file=sys.stderr)
            return 1
    hook = commits.own_hook("reference-transaction", cwd)
    if hook is None:
        return 0
    return subprocess.run([hook, *argv], input=data, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
