#!/usr/bin/python3
"""Run one build with shared dependency caches and worktree-local diagnostics."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys


def _directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise ValueError(f"unsafe directory {path}")
    return path


def _diagnostics(root, common):
    scratch = root / ".agent-tmp"
    if subprocess.check_output(["git", "-C", root, "ls-files", "-z", "--", scratch.name]):
        raise ValueError(f"tracked files under {scratch}")
    _directory(scratch)
    marker = scratch / ".agent-guards-owned"
    if any(scratch.iterdir()):
        if marker.is_symlink() or not marker.is_file() or marker.read_bytes() != b"v1\n":
            raise ValueError(f"unmanaged diagnostics directory {scratch}")
    info = common / "info"
    info.mkdir(exist_ok=True)
    if info.is_symlink():
        raise ValueError(f"unsafe directory {info}")
    with os.fdopen(
        os.open(info / "exclude", os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600),
        "a+b",
    ) as exclude:
        exclude.seek(0)
        rule = b"/.agent-tmp/"
        if rule not in exclude.read().splitlines():
            exclude.write(b"\n" + rule + b"\n")
    if subprocess.run(
        ["git", "-C", root, "check-ignore", "-q", "--", scratch.name], check=False
    ).returncode:
        raise ValueError(f"{scratch} must be gitignored")
    if not marker.exists():
        with marker.open("x", encoding="ascii") as handle:
            handle.write("v1\n")
    return str(scratch)


def _git_path(flag):
    raw = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", flag])
    return Path(os.fsdecode(raw).removesuffix("\n"))


def environment():
    """Preserve caller settings and leave mutable build output paths alone."""
    root, common = _git_path("--show-toplevel"), _git_path("--git-common-dir")
    env = os.environ.copy()
    env["AGENT_TMPDIR"] = _diagnostics(root, common)
    cache = _directory(_directory(common / "agent-guards") / "cache")
    config = ("config", "config.toml", "credentials", "credentials.toml")
    if "CARGO_HOME" not in env and not any((Path.home() / ".cargo" / f).exists() for f in config):
        env["CARGO_HOME"] = str(_directory(cache / "cargo"))
    if "UV_CACHE_DIR" not in env:
        env["UV_CACHE_DIR"] = str(_directory(cache / "uv"))
    env.setdefault("UV_LINK_MODE", "clone")
    if compiler := shutil.which("sccache"):
        if "SCCACHE_DIR" not in env:
            env["SCCACHE_DIR"] = str(_directory(cache / "sccache"))
        if "SCCACHE_SERVER_PORT" not in env:
            key = hashlib.sha256(os.fsencode(env["SCCACHE_DIR"])).hexdigest()
            env.setdefault("SCCACHE_SERVER_UDS", rf"\x00agent-{os.getuid()}-{key}")
        env.setdefault("RUSTC_WRAPPER", compiler)
        env.setdefault("CMAKE_C_COMPILER_LAUNCHER", compiler)
        env.setdefault("CMAKE_CXX_COMPILER_LAUNCHER", compiler)
    return env


def main(args):
    if len(args) < 2 or args[0] != "--":
        print("usage: agent_cache.py -- COMMAND [ARG ...]", file=sys.stderr)
        return 2
    try:
        return os.execvpe(args[1], args[1:], environment())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"agent_cache: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
