#!/usr/bin/python3
"""PreToolUse guard denying a `docker run -v` whose host source under SCRATCH is missing.
The Docker daemon creates a missing `-v` source as root on the shared filesystem;
`--mount type=bind` fails instead, so only `-v`/`--volume` is checked."""

import os
import sys

import commits

SCRATCH = "/scratch"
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
    call = commits.docker_call(segment)
    if call is None:
        return None
    words = call[1][1:] if call[1][:1] == ["container"] else call[1]
    return words[1:] if words[:1] and words[0] in SUBCOMMANDS else None


def container_args(args):
    """Return the volume specs and the command after the image."""
    mounts = []
    j = 0
    while j < len(args):
        token, j = args[j], j + 1
        if token == "--" or not token.startswith("-") or token == "-":
            return mounts, args[j + (token == "--") :]
        if token.startswith("--"):
            name, eq, inline = token.partition("=")
            if eq:
                value = inline
            elif name in BOOL_LONG:
                continue
            else:
                value, j = (args[j] if j < len(args) else None), j + 1
            if name == "--volume" and value is not None:
                mounts.append(value)
            continue
        for k, char in enumerate(token[1:], 1):
            if char in BOOL_SHORT:
                continue
            value = token[k + 1 :]
            if not value:
                value, j = (args[j] if j < len(args) else None), j + 1
            if char == "v" and value is not None:
                mounts.append(value)
            break
    return mounts, []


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
        for spec in container_args(args)[0]:
            source = host_source(spec, cwd)
            if source and commits.contains(SCRATCH, source) and not os.path.exists(source):
                yield source


def explain(found):
    lines = "\n".join(f"  {source}" for source in found)
    return (
        "Blocked: a bind-mount source does not exist, so the Docker daemon "
        f"would create it as root on the shared filesystem:\n{lines}\n"
        "Create it first inside a gitignored directory of the repo you are "
        f"working in (never a new directory elsewhere under {SCRATCH}), or use "
        "`--mount type=bind,...`, which fails instead of creating it."
    )


def main():
    return commits.deny_found(list(dict.fromkeys(violations(commits.payload()))), explain)


if __name__ == "__main__":
    sys.exit(main())
