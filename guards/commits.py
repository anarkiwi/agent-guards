#!/usr/bin/python3
"""Shared hook payload parsing for the guards, for Claude Code and Codex payloads alike.
Follows `cd`, `pushd`, `git -C`, wrappers and command lists through a Bash command to
the bytes each predictable `git commit` in it would record, parses Codex `apply_patch`
text, and finds the session's project directory."""

import io
import json
from collections import namedtuple
import os
import re
import shlex
import subprocess
import sys

SEPARATOR_CHARS = frozenset("();&|\n")
PUNCTUATION = "();<>|&\n"
HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z0-9_]+)\2")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Shell keywords that may precede a simple command in a list.
KEYWORDS = frozenset({"!", "{", "if", "then", "else", "elif", "do", "while", "until"})
# Commands that run their arguments as a command, with their options consuming a value.
WRAPPERS = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "command": frozenset(),
    "exec": frozenset({"-a"}),
    "nohup": frozenset(),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "setsid": frozenset(),
    "sudo": frozenset(
        {
            "-u",
            "--user",
            "-g",
            "--group",
            "-C",
            "--close-from",
            "-D",
            "--chdir",
            "-h",
            "--host",
            "-p",
            "--prompt",
            "-r",
            "--role",
            "-t",
            "--type",
            "-U",
            "--other-user",
            "-T",
            "--command-timeout",
        }
    ),
}
# Wrapper options that change the directory the wrapped command runs in.
CHDIR = {"env": frozenset({"-C", "--chdir"}), "sudo": frozenset({"-D", "--chdir"})}
# git subcommands that change the index or worktree, so a later commit records something else.
GIT_MUTATORS = frozenset(
    "add rm mv restore reset checkout switch stash apply am cherry-pick merge rebase commit "
    "revert pull clean update-index read-tree checkout-index".split()
)
# Variables and options that point git at another repository, index or worktree.
GIT_REDIRECTS = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"})
GIT_REDIRECT_OPTS = frozenset({"--git-dir", "--work-tree"})
# Commands that leave the worktree alone, so a later `commit -a` records the files as they are.
READ_ONLY = frozenset(
    "echo printf ls pwd cat head tail wc grep true false test [ [[ which type date sleep "
    "diff for done fi }".split()
)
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
# docker options consuming the following token, before the subcommand.
DOCKER_VALUE_OPTS = frozenset(
    "-H --host -c --context --config -l --log-level --tlscacert --tlscert --tlskey".split()
)
PROJECT_ENV = ("CLAUDE_PROJECT_DIR", "AGENT_PROJECT_DIR")
PATCH_BEGIN, PATCH_END = "*** Begin Patch", "*** End Patch"
PATCH_HEADERS = {
    "*** Add File: ": "add",
    "*** Delete File: ": "delete",
    "*** Update File: ": "update",
}
PATCH_MOVE, PATCH_EOF, PATCH_ENV = "*** Move to: ", "*** End of File", "*** Environment ID:"

# The real git binary: hooks and guards call it directly, past any wrapper on PATH.
GIT = "/usr/bin/git" if os.access("/usr/bin/git", os.X_OK) else "git"

PatchFile = namedtuple("PatchFile", "action path fragments")
Unwrapped = namedtuple("Unwrapped", "argv wrappers chdir assignments")
CommitArgs = namedtuple("CommitArgs", "all_flag pathspec no_verify messages")
ConfigChange = namedtuple("ConfigChange", "kind key value scope file")

NO_VERIFY = "--no-verify"
# git accepts any unambiguous prefix of a long option; shorter ones clash with --no-verbose.
NO_VERIFY_MIN = len("--no-veri")
# Subcommands whose --no-verify skips a hook.
VERIFY_COMMANDS = frozenset("commit merge am cherry-pick revert rebase push pull".split())
HOOKS_PATH_KEY = "core.hookspath"
CONFIG_SUBCOMMANDS = frozenset("get set unset list edit rename-section remove-section".split())
CONFIG_VALUE_OPTS = frozenset(
    {"-f", "--file", "--blob", "--type", "--default", "--comment", "--value", "--url"}
)
CONFIG_READS = frozenset(
    "--get --get-all --get-regexp --get-urlmatch --list -l --get-color --get-colorbool".split()
)
CONFIG_SCOPES = frozenset({"--system", "--global", "--local", "--worktree"})
CONFIG_OTHER_WRITES = frozenset({"--rename-section", "--remove-section", "--edit", "-e"})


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


class _Lines(io.StringIO):
    """Text stream whose readline stops before the newline, so a comment ends a command."""

    def readline(self, size=-1):
        del size
        start, text = self.tell(), self.getvalue()
        end = text.find("\n", start)
        end = len(text) if end < 0 else end
        self.seek(end)
        return text[start:end]


def drop_heredocs(command, bodies=None):
    """Return command with each heredoc body removed, since its text is data, not commands."""
    kept, pending, body = [], [], []
    for line in command.split("\n"):
        if pending:
            strip, delimiter = pending[0]
            if (line.lstrip("\t") if strip else line) == delimiter:
                pending.pop(0)
                if bodies is not None:
                    bodies.append((kept[-1], "\n".join(body)))
                    body.clear()
            elif bodies is not None:
                body.append(line.lstrip("\t") if strip else line)
            continue
        kept.append(line)
        pending = [(bool(m.group(1)), m.group(3)) for m in HEREDOC.finditer(line)]
    return "\n".join(kept)


def is_separator(token):
    """True for a punctuation token that ends a simple command, such as `&&`, `);` or a newline."""
    return bool(token) and set(token) <= SEPARATOR_CHARS


def chain(command, heredocs=False):
    """Yield (argv, separator) per simple command of a shell command, separator being the
    punctuation token that ends it ('' at the end). Unquoted newlines separate commands;
    heredoc bodies are dropped as data unless heredocs is set."""
    command = command.replace("\\\n", "")
    if not heredocs:
        command = drop_heredocs(command)
    lexer = shlex.shlex(_Lines(command), posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return
    current = []
    for token in tokens:
        if is_separator(token):
            if current:
                yield current, token
            current = []
        else:
            current.append(token)
    if current:
        yield current, ""


def is_pipe(separator):
    """True for a separator that pipes the command before it into the next, `|` or `|&`."""
    return separator.strip("()\n") in ("|", "|&")


def segments(command, heredocs=False):
    """Split a shell command into argv lists, one per simple command. Unquoted newlines
    separate commands; heredoc bodies are dropped as data unless heredocs is set."""
    for argv, _ in chain(command, heredocs):
        yield argv


def _wrapper_options(name, argv):
    """Return (index of the wrapped command, chdir values) past a wrapper's options."""
    opts, chdirs, i = WRAPPERS[name], [], 1
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "-":
        token = argv[i]
        if token == "--":
            return i + 1, chdirs
        if name == "command" and set(token[1:]) & set("vV"):
            return None, chdirs
        opt, eq, inline = token.partition("=")
        takes = opt in opts and not eq
        if opt in CHDIR.get(name, ()):
            chdirs.append(inline if eq else argv[i + 1] if i + 1 < len(argv) else "")
        elif token[:2] in CHDIR.get(name, ()) and not token.startswith("--"):
            chdirs.append(token[2:])
        i += 2 if takes else 1
    return i, chdirs


def unwrap(segment):
    """Return Unwrapped(argv, wrappers, chdir, assignments) for a simple command: the command
    really run once leading keywords, NAME=value assignments and wrapper commands such as
    env, sudo, timeout or nohup are stripped, with the wrappers' names, the directories
    their options change to, and the assignments seen."""
    argv, wrappers, chdir, assignments = list(segment), [], [], []
    while argv:
        name = os.path.basename(argv[0])
        if argv[0] in KEYWORDS:
            argv = argv[1:]
        elif ASSIGNMENT.match(argv[0]):
            assignments.append(argv[0])
            argv = argv[1:]
        elif name in WRAPPERS:
            start, chdirs = _wrapper_options(name, argv)
            if start is None:
                break
            chdir += [path for path in chdirs if path]
            rest = argv[start:]
            if name == "timeout":
                rest = rest[1:]
            wrappers.append(name)
            argv = rest
        else:
            break
    return Unwrapped(argv, wrappers, chdir, assignments)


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


def running(segment, name):
    """Return the Unwrapped command of a segment that runs the program name, else None."""
    run = unwrap(segment)
    return run if run.argv and os.path.basename(run.argv[0]) == name else None


def leading_options(argv, value_opts, start=1):
    """Return ({option: value}, index of the first other word) for the options from
    argv[start]; one in value_opts takes the next word unless it holds `=`."""
    found, i = {}, start
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "-":
        name, eq, value = argv[i].partition("=")
        takes = name in value_opts and not eq
        found[name] = argv[i + 1] if takes and i + 1 < len(argv) else value
        i += 2 if takes else 1
    return found, i


def docker_call(segment):
    """Return (Unwrapped, the words after docker's global options) for a segment running
    docker, else None."""
    run = running(segment, "docker")
    if run is None:
        return None
    return run, run.argv[leading_options(run.argv, DOCKER_VALUE_OPTS)[1] :]


def shell_script(args):
    """Return the script string of `bash -c SCRIPT` given bash's arguments, else None.
    `-o NAME`/`+o NAME`, alone or ending a cluster such as `-euo pipefail`, take a value."""
    i = 0
    while i < len(args):
        token = args[i]
        if token[:1] not in ("-", "+") or token in ("-", "--"):
            return None
        if token.startswith("--"):
            i += 1
            continue
        if "c" in token[1:]:
            return args[i + 1] if i + 1 < len(args) else None
        i += 2 if token[-1] in "oO" else 1
    return None


def git_invocation(segment, cwd):
    """Return (repo dir, subcommand argv, redirected) for a segment running git, else None.
    redirected when --git-dir, --work-tree or a GIT_DIR-style assignment points git elsewhere."""
    run = running(segment, "git")
    if run is None:
        return None
    for path in run.chdir:
        cwd = follow(cwd, path)
    repo, i = skip_git_options(run.argv, cwd)
    redirected = any(a.partition("=")[0] in GIT_REDIRECTS for a in run.assignments) or any(
        opt.partition("=")[0] in GIT_REDIRECT_OPTS for opt in run.argv[1:i]
    )
    return repo, run.argv[i:], redirected


def commit_args(args):
    """Return CommitArgs(all_flag, pathspec, no_verify, messages) for `git commit` arguments."""
    all_flag, no_verify, pathspec, messages, literal = False, False, [], [], False
    j = 0
    while j < len(args):
        token, j = args[j], j + 1
        if literal or not token.startswith("-") or token == "-":
            pathspec.append(token)
        elif token == "--":
            literal = True
        elif token.startswith("--"):
            name, eq, inline = token.partition("=")
            all_flag = all_flag or token == "--all"
            no_verify = no_verify or is_no_verify(name)
            takes = name in COMMIT_VALUE_LONG and not eq
            if name == "--message":
                messages.append(inline if eq else args[j] if j < len(args) else "")
            j += takes
        else:
            for k, char in enumerate(token[1:], 1):
                if char in COMMIT_VALUE_SHORT:
                    attached = k < len(token) - 1
                    if char == "m":
                        messages.append(
                            token[k + 1 :] if attached else args[j] if j < len(args) else ""
                        )
                    j += not attached
                    break
                all_flag = all_flag or char == "a"
                no_verify = no_verify or char == "n"
    return CommitArgs(all_flag, pathspec, no_verify, messages)


def is_no_verify(token):
    """True for --no-verify or an abbreviation of it git would accept."""
    return len(token) >= NO_VERIFY_MIN and NO_VERIFY.startswith(token)


def verify_skip(sub, args):
    """Return the option by which `git sub args` skips a hook (--no-verify, an abbreviation,
    or commit's -n alone or clustered), else None. A commit message is not an option."""
    if sub not in VERIFY_COMMANDS:
        return None
    options = args[: args.index("--")] if "--" in args else args
    if sub == "commit":
        parsed = commit_args(args)
        if not parsed.no_verify:
            return None
        options = [token for token in options if token not in parsed.messages]
    for token in options:
        if is_no_verify(token):
            return token
    return "-n" if sub == "commit" else None


def config_key(key):
    """Return a config key in git's canonical form: section and name lowercased."""
    parts = key.split(".")
    if len(parts) < 2:
        return key.lower()
    return ".".join([parts[0].lower(), *parts[1:-1], parts[-1].lower()])


def _config_option(state, name, value):
    """Fold one `git config` option into state (kind, scope, file, reads)."""
    if name in ("-f", "--file"):
        state.update(scope="--file", file=value)
    elif name in CONFIG_SCOPES:
        state["scope"] = name
    elif name in CONFIG_READS:
        state["reads"] = True
    elif name in ("--unset", "--unset-all"):
        state["kind"] = "unset"
    elif name in ("--add", "--replace-all"):
        state["kind"] = "set"
    elif name in CONFIG_OTHER_WRITES:
        state["kind"] = "other"


def config_change(args):
    """Return ConfigChange(kind, key, value, scope, file) for `git config args` that writes,
    kind being set, unset or other (sections, --edit), else None for a read."""
    state = {"kind": None, "scope": None, "file": None, "reads": False}
    if args and args[0] in CONFIG_SUBCOMMANDS:
        action, args = args[0], args[1:]
        state["reads"] = action in ("get", "list")
        state["kind"] = {"set": "set", "unset": "unset"}.get(
            action, None if state["reads"] else "other"
        )
    positional, j = [], 0
    while j < len(args):
        token, j = args[j], j + 1
        if positional or not token.startswith("-") or token == "-":
            positional.append(token)
            continue
        name, eq, inline = token.partition("=")
        value = None
        if name in CONFIG_VALUE_OPTS:
            value = inline if eq else args[j] if j < len(args) else ""
            j += not eq
        _config_option(state, name, value)
    kind = state["kind"] or ("set" if len(positional) >= 2 else None)
    if state["reads"] or kind is None:
        return None
    key = positional[0] if positional else ""
    value = positional[1] if kind == "set" and len(positional) > 1 else None
    return ConfigChange(kind, key, value, state["scope"], state["file"])


def parse_commit(segment, cwd):
    """Return (repo_dir, all_flag, pathspec) if the segment is a git commit, else None."""
    found = git_invocation(segment, cwd)
    if found is None or found[1][:1] != ["commit"]:
        return None
    args = commit_args(found[1][1:])
    return found[0], args.all_flag, args.pathspec


def git(repo, *args, text=False):
    """Run git in repo, returning stdout, or None if the command fails."""
    try:
        proc = subprocess.run((GIT, "-C", repo) + args, capture_output=True, check=False, text=text)
    except OSError:
        return None
    return proc.stdout if proc.returncode == 0 else None


def own_hook(name, cwd):
    """Return the repo's own executable hook called name, which a system core.hooksPath
    hides, else None."""
    common = git(cwd, "rev-parse", "--git-common-dir", text=True)
    if not common:
        return None
    path = os.path.join(cwd, common.strip(), "hooks", name)
    return path if os.path.isfile(path) and os.access(path, os.X_OK) else None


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


def _target(args):
    """Return the directory operand of cd or pushd, skipping their options."""
    operands = [a for a in args if not a.startswith("-") or a == "-"]
    return operands[0] if operands else None


def commands(event, strict=False):
    """Yield (cwd, argv) for each simple command in a Bash payload, following cd, pushd and
    popd. With strict, cwd is None after a directory change that cannot be known statically."""
    bash = bash_command(event)
    if bash is None:
        return
    cwd = previous = bash[0]
    stack = []
    for segment in segments(bash[1]):
        head, args = segment[0], segment[1:]
        if head == "cd":
            target = _target(args) or "~"
            if target == "-":
                landed = previous
            else:
                landed = follow(cwd, target) if strict else resolve(cwd, target)
            cwd, previous = landed, cwd
        elif head == "pushd":
            target = _target(args)
            if "-n" not in args:
                stack.append(cwd)
                if target is None or target.startswith(("+", "-")):
                    landed = None if strict else cwd
                else:
                    landed = follow(cwd, target) if strict else resolve(cwd, target)
                cwd, previous = landed, cwd
        elif head == "popd":
            landed = stack.pop() if stack else (None if strict else cwd)
            cwd, previous = landed, cwd
        else:
            yield cwd, segment


def toplevel(repo):
    """Return the worktree root holding repo, or None when it is unknown or not a repo."""
    if repo is None:
        return None
    root = git(repo, "rev-parse", "--show-toplevel", text=True)
    return root.strip() if root else None


def _redirects(segment):
    return any(token.partition("=")[0] in GIT_REDIRECTS and "=" in token for token in segment)


def committed(event, wanted=_everything):
    """Yield (repo_root, {path: bytes}) for each git commit in the Bash payload whose content
    can be predicted before the command runs. A commit is skipped -- left to the git
    pre-commit hook -- when its directory is unknown, git is pointed at another repo, index
    or worktree, or an earlier command in the payload changes what it would record."""
    mutated, edited, redirected = set(), False, False
    for cwd, segment in commands(event, strict=True):
        redirected = redirected or _redirects(segment)
        found = git_invocation(segment, cwd)
        if found is None:
            argv = unwrap(segment).argv
            edited = edited or bool(argv and os.path.basename(argv[0]) not in READ_ONLY)
            continue
        repo, sub, elsewhere = found
        if sub[:1] != ["commit"]:
            if sub[:1] and sub[0] in GIT_MUTATORS:
                mutated.add(toplevel(repo))
            continue
        args = commit_args(sub[1:])
        root = toplevel(repo)
        stale = None in mutated or root in mutated or (edited and (args.all_flag or args.pathspec))
        mutated.add(root)
        if root is None or redirected or elsewhere or stale:
            continue
        yield root, commit_contents(root, args.all_flag, args.pathspec, wanted)


def deny(reason):
    """Render the PreToolUse deny payload carrying reason."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def deny_found(found, explain):
    """Print the deny carrying explain(found) when found holds anything; return 0."""
    if found:
        print(json.dumps(deny(explain(found))))
    return 0


def judge(contents, wanted, collect, explain):
    """Return explain(found) for what collect finds in the wanted part of {path: bytes}, else
    None: the shape of every commit check, shared by the PreToolUse guards and pre_commit.py."""
    found = collect({path: blob for path, blob in contents.items() if wanted(path)})
    return explain(found) if found else None


def deny_commits(wanted, verdict):
    """Deny the payload's predictable git commits when verdict(root, contents) returns a
    reason for any of them; return 0."""
    reasons = []
    for root, contents in committed(payload(), wanted):
        found = verdict(root, contents)
        if found:
            reasons.append(found)
    if reasons:
        print(json.dumps(deny("\n\n".join(dict.fromkeys(reasons)))))
    return 0
