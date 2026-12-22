#!/usr/bin/python3
"""Reject co-author trailers for a different coding agent."""

import os
import re
import subprocess
import sys

import commits

SESSIONS = {
    "Codex": ("CODEX_THREAD_ID", "CODEX_SESSION_ID"),
    "Claude Code": ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"),
    "OpenCode": ("OPENCODE", "OPENAGENT_MODEL"),
}
IDENTITIES = {
    "Claude Code": re.compile(
        rb"^(?:anthropic )?claude (?:code|opus|sonnet|haiku|\d)\b|<noreply@anthropic\.com>"
    ),
    "Codex": re.compile(rb"^(?:openai )?(?:codex|chatgpt)\b|<(?:codex|noreply)@openai\.com>"),
    "OpenCode": re.compile(rb"^opencode\b|<noreply@opencode\.ai>"),
}


def active_client():
    clients = [
        client for client, keys in SESSIONS.items() if any(os.environ.get(key) for key in keys)
    ]
    return clients[0] if len(clients) == 1 else None


def mismatch(trailers, client):
    for line in trailers.lower().splitlines():
        key, _, author = line.partition(b":")
        if key.strip() == b"co-authored-by":
            for name, pattern in IDENTITIES.items():
                if name != client and pattern.search(author.strip()):
                    return name
    return None


def main(argv):
    root = os.getcwd()
    own = commits.own_hook("commit-msg", root)
    if own:
        status = subprocess.run([own, *argv], check=False).returncode
        if status:
            return status
    client = active_client()
    if client:
        trailers = commits.git(root, "interpret-trailers", "--parse", "--", argv[0])
        if trailers is None:
            print("agent-guards commit-msg: cannot parse commit trailers", file=sys.stderr)
            return 1
        other = mismatch(trailers, client)
        if other:
            print(
                f"agent-guards commit-msg: {client} session credits {other}. "
                "Remove or correct the Co-authored-by trailer.",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
