#!/usr/bin/python3
"""Shared hook payload parsing for the guards, for Claude Code and Codex payloads alike.
Follows `cd`, `git -C` and `&&` chains through a Bash command to the bytes each
`git commit` in it would record, parses Codex `apply_patch` text, and finds the
session's project directory."""

import json
from collections import namedtuple
import os
import shlex
import subprocess
import sys

SEPARATORS = frozenset({"&&", "||", ";", ";;", "|", "&", "(", ")", "\n"})
# git options consuming the following token, before the subcommand.
GIT_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--exec-path", "--namespace"})
# Commit options consuming a value, so the token after them is not a pathspec.
COMMIT_VALUE_SHORT = frozenset("mFtcC")
COMMIT_VALUE_LONG = frozenset(
    {
        "--message",
        "--file",
        "--author",
        "--date",
        "--template",
        "--cleanup",
        "--reuse-message",
        "--reedit-message",
        "--fixup",
        "--squash",
        "--trailer",
        "--pathspec-from-file",
    }
)
PROJECT_ENV = ("CLAUDE_PROJECT_DIR", "AGENT_PROJECT_DIR")
PATCH_BEGIN, PATCH_END = "*** Begin Patch", "*** End Patch"
PATCH_HEADERS = {
    "*** Add File: ": "add",
    "*** Delete File: ": "delete",
    "*** Update File: ": "update",
}
PATCH_MOVE, PATCH_EOF, PATCH_ENV = "*** Move to: ", "*** End of File", "*** Environment ID:"

PatchFile = namedtuple("PatchFile", "action path fragments")


def resolve(base, path):
    """Resolve path against base, as a shell cd would."""
    return os.path.normpath(os.path.join(base, os.path.expanduser(path)))


def unresolvable(path):
    """Return whether path holds a shell expansion a guard cannot evaluate."""
    return "$" in path or "`" in path


def follow(base, path):
    """Resolve path against base as cd would; None when either is unknown."""
    if unresolvable(path):
        return None
    path = os.path.expanduser(path)
    if os.path.isabs(path):
        return os.path.normpath(path)
    return None if base is None else resolve(base, path)


UNRESOLVED = (
    "Blocked: these commands run git in a directory named by a shell expansion "
    "(`$VAR`, `$(...)` or backticks in a cd or git -C target), so the guards cannot "
    "check what they would do:\n{commands}\n"
    "Use a literal path, e.g. run the expansion first and cd to the path it prints."
)


def segments(command):
    """Split a shell command into argv lists, one per simple command."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return
    current = []
    for token in tokens:
        if token in SEPARATORS:
            yield current
            current = []
        else:
            current.append(token)
    yield current


def skip_git_options(segment, cwd):
    """Return (repo_dir, index of the subcommand) for a git invocation."""
    repo, i = cwd, 1
    while i < len(segment):
        token = segment[i]
        if not token.startswith("-"):
            break
        name, _, inline = token.partition("=")
        takes_value = name in GIT_VALUE_OPTS and not inline
        value = inline or (segment[i + 1] if takes_value and i + 1 < len(segment) else "")
        if name == "-C" and value:
            repo = follow(repo, value)
        i += 2 if takes_value else 1
    return repo, i


def parse_commit(segment, cwd):
    """Return (repo_dir, all_flag, pathspec) if the segment is a git commit, else None."""
    if not segment or os.path.basename(segment[0]) != "git":
        return None
    repo, i = skip_git_options(segment, cwd)
    if i >= len(segment) or segment[i] != "commit":
        return None
    args, all_flag, pathspec, literal = segment[i + 1 :], False, [], False
    j = 0
    while j < len(args):
        token, j = args[j], j + 1
        if literal or not token.startswith("-") or token == "-":
            pathspec.append(token)
        elif token == "--":
            literal = True
        elif token.startswith("--"):
            all_flag = all_flag or token == "--all"
            j += token.partition("=")[0] in COMMIT_VALUE_LONG and "=" not in token
        else:
            for k, char in enumerate(token[1:], 1):
                if char in COMMIT_VALUE_SHORT:
                    j += k == len(token) - 1
                    break
                all_flag = all_flag or char == "a"
    return repo, all_flag, pathspec


def git(repo, *args, text=False):
    """Run git in repo, returning stdout, or None if the command fails."""
    try:
        proc = subprocess.run(
            ("git", "-C", repo) + args, capture_output=True, check=False, text=text
        )
    except OSError:
        return None
    return proc.stdout if proc.returncode == 0 else None


def _names(out):
    return [name for name in (out or "").split("\0") if name]


def _everything(path):
    return bool(path)


def commit_contents(repo, all_flag, pathspec, wanted=_everything):
    """Return {path: bytes} for the files this commit would record that wanted() selects."""
    if pathspec:
        base = "HEAD" if git(repo, "rev-parse", "--verify", "--quiet", "HEAD") else "--cached"
        sources = dict.fromkeys(
            _names(
                git(
                    repo,
                    "diff",
                    "--name-only",
                    "--diff-filter=ACMR",
                    "-z",
                    base,
                    "--",
                    *pathspec,
                    text=True,
                )
            ),
            False,
        )
    else:
        sources = dict.fromkeys(
            _names(
                git(repo, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z", text=True)
            ),
            True,
        )
        if all_flag:
            sources.update(
                dict.fromkeys(
                    _names(git(repo, "diff", "--name-only", "--diff-filter=ACMR", "-z", text=True)),
                    False,
                )
            )
    contents = {}
    for path, from_index in sources.items():
        if not wanted(path):
            continue
        if from_index:
            content = git(repo, "show", f":{path}")
        else:
            try:
                with open(os.path.join(repo, path), "rb") as handle:
                    content = handle.read()
            except OSError:
                content = None
        if content is not None:
            contents[path] = content
    return contents


def payload():
    """Return the hook payload waiting on stdin, or None if it is not JSON."""
    try:
        return json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return None


def contains(root, path):
    """Return whether path, symlinks resolved, lies within root."""
    root, path = os.path.realpath(root), os.path.realpath(path)
    return os.path.commonpath((root, path)) == root


def project_dir(event):
    """Return the session's project directory: env, then workspace_roots[0], cwd, getcwd."""
    for name in PROJECT_ENV:
        if os.environ.get(name):
            return os.environ[name]
    event = event if isinstance(event, dict) else {}
    roots = event.get("workspace_roots")
    if isinstance(roots, list) and roots and isinstance(roots[0], str) and roots[0]:
        return roots[0]
    cwd = event.get("cwd")
    return cwd if isinstance(cwd, str) and cwd else os.getcwd()


def _patch_header(line):
    for prefix, action in PATCH_HEADERS.items():
        if line.startswith(prefix):
            return action, line[len(prefix) :].strip()
    return None


def _patch_body(action, lines):
    """Return the new-side fragments of one file section, or None if it is malformed."""
    if action == "delete":
        return [] if not lines else None
    if action == "add":
        if any(not line.startswith("+") for line in lines):
            return None
        return ["".join(line[1:] + "\n" for line in lines)]
    hunks = []
    for line in lines:
        if line.startswith("@@"):
            hunks.append([])
        elif line == PATCH_EOF:
            continue
        elif line[:1] in ("", " ", "-", "+"):
            if not hunks:
                hunks.append([])
            if line[:1] != "-":
                hunks[-1].append(line[1:])
        else:
            return None
    return ["".join(line + "\n" for line in hunk) for hunk in hunks]


def parse_patch(text):
    """Return a PatchFile(action, path, fragments) per file of an apply_patch text, [] if malformed.
    action is add, update or delete; path is the destination (the Move to path when
    present); fragments hold the new file for add and each hunk's new side for update."""
    lines = [line.rstrip("\r") for line in (text or "").strip().split("\n")]
    if len(lines) < 2 or lines[0].strip() != PATCH_BEGIN or lines[-1].strip() != PATCH_END:
        return []
    sections = []
    for line in lines[1:-1]:
        header = _patch_header(line)
        if header is not None:
            sections.append([header[0], header[1], []])
        elif line.startswith(PATCH_ENV):
            continue
        elif not sections:
            return []
        elif line.startswith(PATCH_MOVE) and sections[-1][0] == "update" and not sections[-1][2]:
            sections[-1][1] = line[len(PATCH_MOVE) :].strip()
        else:
            sections[-1][2].append(line)
    files = []
    for action, path, body in sections:
        fragments = _patch_body(action, body)
        if fragments is None or not path:
            return []
        files.append(PatchFile(action, path, fragments))
    return files


def bash_command(event):
    """Return (cwd, command string) of a Bash payload, else None."""
    if not event or event.get("tool_name") != "Bash":
        return None
    return event.get("cwd") or os.getcwd(), event.get("tool_input", {}).get("command", "")


def commands(event, strict=False):
    """Yield (cwd, argv) for each simple command in a Bash payload, following cd.
    With strict, cwd is None after a cd whose target cannot be known statically."""
    bash = bash_command(event)
    if bash is None:
        return
    cwd = previous = bash[0]
    for segment in segments(bash[1]):
        if segment and segment[0] == "cd":
            target = segment[1] if len(segment) > 1 else "~"
            if target == "-":
                landed = previous
            else:
                landed = follow(cwd, target) if strict else resolve(cwd, target)
            cwd, previous = landed, cwd
        else:
            yield cwd, segment


def committed(event, wanted=_everything):
    """Yield (repo_root, {path: bytes}) for every git commit the Bash payload would run;
    (None, command text) for one whose directory is a shell expansion."""
    for cwd, segment in commands(event, strict=True):
        commit = parse_commit(segment, cwd)
        if commit is None:
            continue
        repo, all_flag, pathspec = commit
        if repo is None:
            yield None, " ".join(segment)
            continue
        root = git(repo, "rev-parse", "--show-toplevel", text=True)
        if root is None:
            continue
        root = root.strip()
        yield root, commit_contents(root, all_flag, pathspec, wanted)


def deny(reason):
    """Render the PreToolUse deny payload carrying reason."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def deny_commits(wanted, collect, explain):
    """Deny the payload's git commits if collect(root, contents) finds anything; return 0."""
    found, unknown = [], []
    for root, contents in committed(payload(), wanted):
        if root is None:
            unknown.append(contents)
        else:
            found += collect(root, contents)
    reasons = [explain(found)] if found else []
    if unknown:
        reasons.append(UNRESOLVED.format(commands="\n".join(f"  {c}" for c in unknown)))
    if reasons:
        print(json.dumps(deny("\n\n".join(reasons))))
    return 0
