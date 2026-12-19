#!/usr/bin/python3
"""PreToolUse guard denying a Bash command that would skip or replace the git commit hooks:
--no-verify and its abbreviations, `git commit -n`, any mention of core.hooksPath, and
the variables that swap out git's system or global config. The raw text is scanned as
well as the parsed commands, so a `bash -c` string or a heredoc cannot hide them."""

import json
import os
import re
import sys

import commits

NO_VERIFY = re.compile(r"--no-veri")
HOOKS_PATH = re.compile(r"hookspath", re.I)
CONFIG_ENV = re.compile(r"\bGIT_CONFIG_(?:GLOBAL|SYSTEM|NOSYSTEM)\b")
SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
XARGS_VALUE_OPTS = frozenset(
    {"-a", "-d", "-E", "-e", "-I", "-i", "-L", "-l", "-n", "-P", "-s", "--arg-file"}
)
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


def scan(command, depth=0):
    """Return (commits run with -n, commit messages) in command and the commands it nests."""
    short, messages = [], []
    for segment in commits.segments(command, heredocs=True):
        argv = commits.unwrap(segment).argv
        if not argv:
            continue
        found = commits.git_invocation(argv, None)
        if found is not None and found[1][:1] == ["commit"]:
            args = commits.commit_args(found[1][1:])
            messages += args.messages
            if args.no_verify and "--no-verify" not in found[1]:
                short.append(" ".join(argv))
            continue
        inner = nested(argv)
        if inner is not None and depth < MAX_DEPTH:
            more_short, more_messages = scan(inner, depth + 1)
            short += more_short
            messages += more_messages
    return short, messages


def bypasses(command):
    """Return a description of each way command would skip or replace the commit hooks."""
    short, messages = scan(command)
    quoted = sum(len(NO_VERIFY.findall(message)) for message in messages)
    found = []
    if len(NO_VERIFY.findall(command)) > quoted:
        found.append("--no-verify")
    found += [f"`{cmd}` (-n is --no-verify)" for cmd in short]
    if HOOKS_PATH.search(command):
        found.append("core.hooksPath")
    found += sorted(set(CONFIG_ENV.findall(command)))
    return found


def main():
    bash = commits.bash_command(commits.payload())
    found = bypasses(bash[1]) if bash else []
    if found:
        print(json.dumps(commits.deny(DIRECTIVE.format(found=", ".join(found)))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
