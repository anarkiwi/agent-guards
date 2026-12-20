#!/usr/bin/python3
"""PreToolUse guard giving early feedback on a Bash command that would skip or replace the
git commit hooks: --no-verify and its abbreviations, `git commit -n`, a core.hooksPath
override or write, an alias that skips the hooks, the variables that swap out git's
config, and those words assembled from shell expansions. Commands are judged on their
dequoted argv, so a commit message, a heredoc body and a read-only query pass."""

import json
import os
import re
import shlex
import sys

import commits

SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
XARGS_VALUE_OPTS = frozenset(
    {"-a", "-d", "-E", "-e", "-I", "-i", "-L", "-l", "-n", "-P", "-s", "--arg-file"}
)
# Commands that only read or search text, so naming core.hooksPath in them changes nothing.
READERS = frozenset(
    "grep egrep fgrep rg ag ack cat less more head tail wc file stat ls find man diff "
    "bat jq".split()
)
DECLARE = frozenset({"export", "declare", "typeset", "local", "readonly"})
CONFIG_ENV = re.compile(r"GIT_CONFIG_(?:GLOBAL|SYSTEM|NOSYSTEM)")
CONFIG_INDIRECT = re.compile(r"GIT_CONFIG_(?:PARAMETERS|KEY_\d+|VALUE_\d+)")
EXPANSION = re.compile(r"[$`%]")
BYPASS_WORD = re.compile(r"--no-|hookspath|no-veri", re.I)
HOOKS_PATH = re.compile(r"hookspath", re.I)
RAW_NO_VERIFY = re.compile(r"--no-veri")
MAX_DEPTH = 8

DIRECTIVE = (
    "Blocked: the git commit hooks are managed by the container, and this command would "
    "skip or replace them ({found}). Fix the problem the hook reports instead, then commit."
)


def _skip_options(args, value_opts):
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        i += 2 if args[i] in value_opts else 1
    return args[i:]


def nested(argv):
    """Return the command text a shell, eval or xargs would run, else None."""
    name, args = os.path.basename(argv[0]), argv[1:]
    if name in SHELLS:
        return commits.shell_script(args)
    if name == "eval":
        return " ".join(args)
    if name == "xargs":
        return " ".join(_skip_options(args, XARGS_VALUE_OPTS)) or None
    return None


def shell_fed_heredocs(command):
    """Yield the body of each heredoc whose line runs a shell, which reads it as commands;
    any other heredoc, such as a commit message for `git commit -F -`, is data."""
    lines, pending = command.split("\n"), []
    for line in lines:
        if pending:
            strip, delimiter, feeds, body = pending[0]
            if (line.lstrip("\t") if strip else line) == delimiter:
                pending.pop(0)
                if feeds:
                    yield "\n".join(body)
            else:
                body.append(line)
            continue
        found = list(commits.HEREDOC.finditer(line))
        if found:
            feeds = any(
                os.path.basename(argv[0]) in SHELLS and commits.shell_script(argv[1:]) is None
                for argv in (commits.unwrap(s).argv for s in commits.segments(line))
                if argv
            )
            pending = [(bool(m.group(1)), m.group(3), feeds, []) for m in found]


def _assignment(token):
    """Return why a NAME=value assignment swaps git's config or carries --no-verify."""
    name, _, value = token.partition("=")
    if CONFIG_ENV.fullmatch(name):
        return name
    if CONFIG_INDIRECT.fullmatch(name) and HOOKS_PATH.search(value):
        return f"{name} setting core.hooksPath"
    if "GIT_CONFIG" in name and EXPANSION.search(name):
        return f"`{token}` (a GIT_CONFIG variable named by an expansion)"
    if any(commits.is_no_verify(word) for word in value.split()):
        return f"`{token}` (--no-verify in a variable)"
    return None


def _config_key(key, what):
    """Return why a -c/--config-env/config key overrides the hooks, else None."""
    name = key.partition("=")[0]
    if HOOKS_PATH.search(name):
        return f"core.hooksPath via {what}"
    if "$" in name or "`" in name:
        return f"`{key}` (a config key named by an expansion, via {what})"
    return None


def _globals(argv):
    """Return findings among git's global options: -c and --config-env overrides."""
    found, i = [], 1
    while i < len(argv) and argv[i].startswith("-"):
        token = argv[i]
        name, eq, inline = token.partition("=")
        value = inline if eq else argv[i + 1] if i + 1 < len(argv) else ""
        if name in ("-c", "--config-env"):
            reason = _config_key(value, f"git {name}")
            key, _, setting = value.partition("=")
            if reason is None and commits.config_key(key).startswith("alias."):
                reason = _alias(setting)
            if reason:
                found.append(reason)
        i += 1 if eq or name not in commits.GIT_VALUE_OPTS | {"--config-env"} else 2
    return found


def _alias(value):
    """Return why an alias definition would skip the hooks, else None."""
    if value.startswith("!"):
        if BYPASS_WORD.search(value):
            return f"the shell alias `{value}`"
        runs = [commits.unwrap(s).argv for s in commits.segments(value[1:])]
        runs = [
            found[1] for argv in runs for found in [commits.git_invocation(argv, None)] if found
        ]
    else:
        try:
            runs = [shlex.split(value)]
        except ValueError:
            return None
    for argv in runs:
        if argv and commits.verify_skip(argv[0], argv[1:]):
            return f"the alias `{value}` (skips the hooks)"
    return None


def _config(args):
    """Return findings for `git config args`: writes of core.hooksPath and bad aliases.
    Reads, and unsetting core.hooksPath outside --system (which restores it), pass."""
    change = commits.config_change(args)
    if change is None or change.kind == "other":
        return []
    reason = _config_key(change.key, "git config")
    if reason and change.kind == "unset" and change.scope != "--system" and "$" not in reason:
        return []
    if reason:
        return [reason]
    if change.kind == "set" and commits.config_key(change.key).startswith("alias."):
        reason = _alias(change.value or "")
    return [reason] if reason else []


def _git(argv):
    """Return findings for one git invocation's dequoted argv."""
    found = _globals(argv)
    _, i = commits.skip_git_options(argv, None)
    sub, args = (argv[i], argv[i + 1 :]) if i < len(argv) else (None, [])
    if sub == "config":
        return found + _config(args)
    flag = commits.verify_skip(sub, args)
    if flag:
        note = {"-n": " (-n is --no-verify)", commits.NO_VERIFY: ""}.get(
            flag, " (an abbreviation of --no-verify)"
        )
        found.append(f"`git {sub} {flag}`{note}")
    messages = set(commits.commit_args(args).messages) if sub == "commit" else set()
    for token in args:
        if token not in messages and token.startswith("-") and EXPANSION.search(token):
            if BYPASS_WORD.search(token) or token.startswith("--no"):
                found.append(f"`{token}` (an option built by a shell expansion)")
    return found


def _command(argv, assignments):
    """Return findings for one simple command, its leading assignments included."""
    found = [r for r in map(_assignment, assignments) if r]
    if not argv:
        return found
    name = os.path.basename(argv[0])
    if name in DECLARE:
        found += [r for r in map(_assignment, argv[1:]) if r]
    if name == "git":
        return found + _git(argv)
    if name in READERS:
        return found
    for token in argv[1:]:
        if HOOKS_PATH.search(token):
            found.append(f"core.hooksPath (written by `{name}`)")
        elif BYPASS_WORD.search(token) and EXPANSION.search(token):
            found.append(f"`{token}` (built by a shell expansion)")
        elif CONFIG_ENV.search(token) and name not in ("echo", "printf"):
            found.append(CONFIG_ENV.search(token).group(0))
    return found


def parses(command):
    """True when the shell lexer accepts command; otherwise it is scanned as raw text."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=commits.PUNCTUATION)
    lexer.whitespace_split = True
    try:
        list(lexer)
    except ValueError:
        return False
    return True


def bypasses(command, depth=0):
    """Return a description of each way command would skip or replace the commit hooks."""
    if not parses(commits.drop_heredocs(command)):
        found = ["--no-verify"] if RAW_NO_VERIFY.search(command) else []
        return found + (["core.hooksPath"] if HOOKS_PATH.search(command) else [])
    found = []
    for segment in commits.segments(command):
        run = commits.unwrap(segment)
        found += _command(run.argv, run.assignments)
        inner = nested(run.argv) if run.argv else None
        if inner is not None and depth < MAX_DEPTH:
            found += bypasses(inner, depth + 1)
    if depth < MAX_DEPTH:
        for body in shell_fed_heredocs(command):
            found += bypasses(body, depth + 1)
    return list(dict.fromkeys(found))


def main():
    bash = commits.bash_command(commits.payload())
    found = bypasses(bash[1]) if bash else []
    if found:
        print(json.dumps(commits.deny(DIRECTIVE.format(found=", ".join(found)))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
