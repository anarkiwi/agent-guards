#!/usr/bin/python3
"""Give an agent container its host's remote buildx builder.

builder.py args [NAME]  on the host: NUL-terminated `docker run` options
builder.py seed         in the container: write the builder definition"""

import ipaddress
import json
import os
import socket
import sys
import urllib.parse
from pathlib import Path

DEFAULT_NAME = "finf-agent"
NAME_VAR = "AGENT_BUILDER_NAME"
INSTANCE_VAR = "AGENT_BUILDER_INSTANCE"
TLS_OPTS = ("cacert", "cert", "key")


def warn(message):
    print(f"!! builder: {message}", file=sys.stderr)


def instance_path(name):
    """The file buildx keeps the definition of builder `name` in."""
    config = os.environ.get("BUILDX_CONFIG")
    if not config:
        config = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker", "buildx")
    return Path(config, "instances", name)


def host_entry(endpoint):
    """(name, address) as this host resolves an endpoint, or None where the
    container must resolve it itself."""
    name = urllib.parse.urlsplit(endpoint).hostname
    if not name:
        return None
    try:
        found = socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)
    except OSError:
        return None
    addresses = [ipaddress.ip_address(info[4][0].partition("%")[0]) for info in found]
    usable = sorted((a for a in addresses if not a.is_loopback), key=lambda a: a.version)
    if not usable or name in map(str, addresses):
        return None
    return name, str(usable[0])


def run_args(name):
    """`docker run` options handing builder `name` to a container; none where
    this account has no such builder."""
    if not name:
        return []
    path = instance_path(name)
    try:
        definition = json.loads(path.read_text(encoding="utf-8"))
        nodes = definition["Nodes"]
        files, keys = [], []
        for node in nodes:
            opts = node.get("DriverOpts") or {}
            files += [opts[opt] for opt in TLS_OPTS if opt in opts]
            keys += [opts["key"]] if "key" in opts else []
        for file in files:
            os.stat(file)
        groups = sorted({os.stat(key).st_gid for key in keys})
    except FileNotFoundError as exc:
        if Path(exc.filename) != path:
            warn(f"{name} not passed in: {exc.filename} is missing")
        return []
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        warn(f"{name} not passed in: {exc}")
        return []
    args = ["-e", f"{NAME_VAR}={name}", "-e", f"{INSTANCE_VAR}={json.dumps(definition)}"]
    for directory in sorted({os.path.dirname(file) for file in files}):
        args += ["-v", f"{directory}:{directory}:ro"]
    for group in groups:
        args += ["--group-add", str(group)]
    for entry in sorted({host_entry(node["Endpoint"]) for node in nodes} - {None}):
        args += ["--add-host", ":".join(entry)]
    return args


def seed():
    """Write the definition run_args() passed in, where buildx reads it."""
    name, definition = os.environ.get(NAME_VAR), os.environ.get(INSTANCE_VAR)
    if not name or not definition:
        return
    path = instance_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(definition, encoding="utf-8")
        path.chmod(0o600)
    except OSError as exc:
        warn(f"{name} not set up: {exc}")


def main(argv):
    match argv:
        case ["args", *name] if len(name) <= 1:
            for arg in run_args(name[0] if name else DEFAULT_NAME):
                sys.stdout.write(f"{arg}\0")
        case ["seed"]:
            seed()
        case _:
            warn("usage: builder.py args [NAME] | seed")
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
