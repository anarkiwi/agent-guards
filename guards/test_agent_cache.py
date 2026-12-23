"""Exercise cache selection across real linked worktrees."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

import agent_cache
import hooktest


@pytest.fixture(autouse=True)
def isolate(repo, monkeypatch):
    monkeypatch.chdir(repo)
    for key in list(os.environ):
        if key.startswith(("CARGO_", "UV_", "SCCACHE_", "RUSTC_", "CMAKE_")):
            monkeypatch.delenv(key)


def test_common_cache(repo, monkeypatch):
    hooktest.git(repo, "commit", "--quiet", "--allow-empty", "-m", "root")
    linked = repo.parent / "linked"
    hooktest.git(repo, "worktree", "add", "-b", "topic", linked)
    compiler = hooktest.shim(repo.parent / "sccache", "exit 0")
    monkeypatch.setenv("PATH", f"{repo.parent}:{os.environ['PATH']}")
    base = agent_cache.environment()
    sub = linked / "source"
    sub.mkdir()
    monkeypatch.chdir(sub)
    child = agent_cache.environment()
    cache = repo / ".git" / "agent-guards" / "cache"
    for key, name in (("UV_CACHE_DIR", "uv"), ("CARGO_HOME", "cargo"), ("SCCACHE_DIR", "sccache")):
        assert base[key] == child[key] == str(cache / name)
    assert base["SCCACHE_SERVER_UDS"] == child["SCCACHE_SERVER_UDS"]
    assert child["RUSTC_WRAPPER"] == child["CMAKE_CXX_COMPILER_LAUNCHER"] == str(compiler)
    assert child["UV_LINK_MODE"] == "clone"
    assert "CARGO_TARGET_DIR" not in child
    assert "UV_PROJECT_ENVIRONMENT" not in child
    assert child["AGENT_TMPDIR"] == str(linked / ".agent-tmp")
    marker = Path(child["AGENT_TMPDIR"]) / ".agent-guards-owned"
    assert marker.read_bytes() == b"v1\n"
    hooktest.git(linked, "check-ignore", str(marker))
    assert (repo / ".git/info/exclude").read_bytes().count(b"/.agent-tmp/") == 1


def test_command(repo, monkeypatch):
    monkeypatch.setenv("CARGO_HOME", "/private/cargo")
    monkeypatch.setenv("UV_LINK_MODE", "copy")
    monkeypatch.setattr(agent_cache.shutil, "which", lambda _: None)
    env = agent_cache.environment()
    assert "RUSTC_WRAPPER" not in env
    assert env["UV_LINK_MODE"] == "copy"
    result = subprocess.run(
        [
            sys.executable,
            agent_cache.__file__,
            "--",
            "sh",
            "-c",
            'echo "$CARGO_HOME" "$AGENT_TMPDIR" "$0"; exit 42',
            "a b",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 42
    assert result.stdout.strip() == f"/private/cargo {repo}/.agent-tmp a b"


@pytest.mark.parametrize("kind", ["tracked", "symlink", "unowned", "marker", "exclude", "negated"])
def test_refusal(repo, kind):
    scratch = repo / ".agent-tmp"
    scratch.mkdir()
    if kind == "tracked":
        hooktest.stage(repo, ".agent-tmp/source", "tracked")
    elif kind == "symlink":
        scratch.rmdir()
        scratch.symlink_to(repo)
    elif kind == "marker":
        (scratch / ".agent-guards-owned").symlink_to(repo / ".git/HEAD")
    elif kind == "exclude":
        exclude = repo / ".git/info/exclude"
        exclude.unlink(missing_ok=True)
        exclude.symlink_to(repo / ".git/HEAD")
    elif kind == "negated":
        (repo / ".gitignore").write_text("!/.agent-tmp/\n")
    else:
        (scratch / "source").touch()
    with pytest.raises((OSError, ValueError)):
        agent_cache.environment()
    assert not (repo / ".git/agent-guards/cache").exists()


def test_usage():
    assert agent_cache.main(["--"]) == 2
    assert agent_cache.main(["--", "./no-such-command"]) == 1


@pytest.mark.parametrize("name", ["cargo", "uv", "sccache"])
def test_cache_symlink(repo, monkeypatch, name):
    cache = repo / ".git/agent-guards/cache"
    cache.mkdir(parents=True)
    (cache / name).symlink_to(repo)
    monkeypatch.setattr(agent_cache.shutil, "which", lambda _: "/opt/sccache")
    with pytest.raises(ValueError, match="unsafe directory"):
        agent_cache.environment()


@pytest.mark.parametrize("name", ["config.toml", "credentials"])
def test_registry_settings(name):
    home = Path.home() / ".cargo"
    home.mkdir(exist_ok=True)
    (home / name).touch()
    assert "CARGO_HOME" not in agent_cache.environment()
