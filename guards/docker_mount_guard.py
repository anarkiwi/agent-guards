#!/usr/bin/python3
"""PreToolUse guard denying a `docker run -v` whose host source under SCRATCH is missing.
The Docker daemon creates a missing `-v` source as root on the shared filesystem;
`--mount type=bind` fails instead, so only `-v`/`--volume` is checked."""

import json
import os
import sys

import commits

SCRATCH = "/scratch"
GLOBAL_VALUE_OPTS = frozenset(
    {
        "-H",
        "--host",
        "-c",
        "--context",
        "--config",
        "-l",
        "--log-level",
        "--tlscacert",
        "--tlscert",
        "--tlskey",
    }
)
BOOL_LONG = frozenset(
    {
        "--detach",
        "--interactive",
        "--tty",
        "--rm",
        "--privileged",
        "--init",
        "--publish-all",
        "--read-only",
        "--no-healthcheck",
        "--oom-kill-disable",
        "--sig-proxy",
        "--disable-content-trust",
        "--quiet",
        "--help",
        "--use-api-socket",
    }
)
BOOL_SHORT = frozenset("ditPq")
SUBCOMMANDS = frozenset({"run", "create"})
HOST_PREFIXES = ("/", "~", "./", "../")


def run_args(segment):
    """Return the arguments after `docker [container] run|create`, else None."""
    segment = commits.unwrap(segment).argv
    if not segment or os.path.basename(segment[0]) != "docker":
        return None
    i = 1
    while i < len(segment) and segment[i].startswith("-"):
        name, eq, _ = segment[i].partition("=")
        i += 2 if name in GLOBAL_VALUE_OPTS and not eq else 1
    if segment[i : i + 1] == ["container"]:
        i += 1
    if i >= len(segment) or segment[i] not in SUBCOMMANDS:
        return None
    return segment[i + 1 :]


def volumes(args):
    """Yield each `-v`/`--volume` value among the options before the image."""
    j = 0
    while j < len(args):
        token, j = args[j], j + 1
        if token == "--" or not token.startswith("-") or token == "-":
            return
        if token.startswith("--"):
            name, eq, inline = token.partition("=")
            if eq:
                value = inline
            elif name in BOOL_LONG:
                continue
            else:
                value, j = (args[j] if j < len(args) else None), j + 1
            if name == "--volume" and value is not None:
                yield value
            continue
        for k, char in enumerate(token[1:], 1):
            if char in BOOL_SHORT:
                continue
            value = token[k + 1 :]
            if not value:
                value, j = (args[j] if j < len(args) else None), j + 1
            if char == "v" and value is not None:
                yield value
            break


def host_source(spec, cwd):
    """Return the resolved host path a volume spec binds, else None."""
    source, colon, _ = spec.partition(":")
    if not colon or "$" in source:
        return None
    if not (source.startswith(HOST_PREFIXES) or source in (".", "..")):
        return None
    return os.path.realpath(commits.resolve(cwd, source))


def violations(event):
    """Yield each missing bind-mount source under SCRATCH the payload would create."""
    for cwd, segment in commits.commands(event):
        args = run_args(segment)
        if args is None:
            continue
        for spec in volumes(args):
            source = host_source(spec, cwd)
            if source and commits.contains(SCRATCH, source) and not os.path.exists(source):
                yield source


def main():
    found = list(dict.fromkeys(violations(commits.payload())))
    if found:
        lines = "\n".join(f"  {source}" for source in found)
        print(
            json.dumps(
                commits.deny(
                    "Blocked: a bind-mount source does not exist, so the Docker daemon "
                    f"would create it as root on the shared filesystem:\n{lines}\n"
                    "Create it first inside a gitignored directory of the repo you are "
                    f"working in (never a new directory elsewhere under {SCRATCH}), or use "
                    "`--mount type=bind,...`, which fails instead of creating it."
                )
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
