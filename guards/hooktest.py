"""Fixtures and helpers shared by the guard tests: a throwaway repo and the hook payloads."""

import io
import json
import os
import subprocess
import sys

import pytest

import ci_versions

HERE = os.path.dirname(os.path.abspath(__file__))
# git hook name -> the guard module its shim runs, as render.py installs them.
HOOK_MODULES = {
    "commit-msg": "commit_msg.py",
    "pre-commit": "pre_commit.py",
    "pre-merge-commit": "pre_merge_commit.py",
    "pre-push": "pre_push.py",
    "reference-transaction": "ref_transaction.py",
}


def git(repo, *args):
    subprocess.run(("git", "-C", str(repo)) + args, check=True, capture_output=True)


def stage(repo, name, content):
    blob = content if isinstance(content, bytes) else content.encode()
    (repo / name).write_bytes(blob)
    git(repo, "add", name)


@pytest.fixture(name="repo")
def repo_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv(
        "RUSTUP_HOME", os.environ.get("RUSTUP_HOME", os.path.expanduser("~/.rustup"))
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "--quiet", "--initial-branch=main")
    git(path, "config", "user.email", "hook@example.invalid")
    git(path, "config", "user.name", "Hook Test")
    return path


def shim(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def own_hook(repo, body, name="pre-commit"):
    """Install the repo's own hook, the one the agent-guards hooks chain to."""
    path = repo / ".git" / "hooks" / name
    path.parent.mkdir(exist_ok=True)
    return shim(path, body)


@pytest.fixture(name="stack")
def stack_fixture(repo, tmp_path, monkeypatch):
    """The repo, with git run as the client images run it: the wrapper first on PATH and
    a system config naming the hooks directory, whose shims run this checkout's guards."""
    hooks = tmp_path / "git-hooks"
    hooks.mkdir()
    for hook, module in HOOK_MODULES.items():
        shim(hooks / hook, f'exec {sys.executable} {HERE}/{module} "$@"')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = f"{HERE}/git_wrapper.py"
    shim(bin_dir / "git", f'exec {sys.executable} -I -S {wrapper} {hooks} "$@"')
    system = tmp_path / "gitconfig-system"
    system.write_text(f"[core]\n\thooksPath = {hooks}\n")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return repo


def sh(command, cwd, **kwargs):
    """Run a shell command as the agent would; return the CompletedProcess (text)."""
    return subprocess.run(
        command, shell=True, cwd=cwd, capture_output=True, text=True, check=False, **kwargs
    )


@pytest.fixture(name="project_env", autouse=True)
def project_env_fixture(monkeypatch):
    """Clear the project directory variables, so the host session's never leak into a test."""
    for name in ("CLAUDE_PROJECT_DIR", "AGENT_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(name="offline", autouse=True)
def offline_fixture(tmp_path, monkeypatch):
    """Keep the CI version lookups off the network and out of the real cache, with every
    memo cleared, so no test depends on the network or on another test."""

    def unreachable(url):
        raise OSError(f"tests do not fetch {url}")

    monkeypatch.setattr(ci_versions, "download", unreachable)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    for memo in (
        ci_versions.lookup,
        ci_versions.ci_version,
        ci_versions.uses,
        ci_versions.installed,
    ):
        memo.cache_clear()
    return unreachable


def bash(command, cwd):
    return {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}


def codex(tool_name, tool_input, cwd, **extra):
    """A Codex CLI PreToolUse payload, with every field Codex sends."""
    return {
        "session_id": "0199a000-0000-7000-8000-000000000000",
        "turn_id": "turn-1",
        "transcript_path": str(cwd) + "/.codex/rollout.jsonl",
        "cwd": str(cwd),
        "hook_event_name": "PreToolUse",
        "model": "gpt-5-codex",
        "permission_mode": "default",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "tool_use_id": "call_1",
        "workspace_roots": [str(cwd)],
        "agent_id": "agent-1",
        "agent_type": "default",
        "parent_tool_use_id": None,
        "workspace_cwd": str(cwd),
        "tool_target_is_remote": False,
        **extra,
    }


def codex_bash(command, cwd, **extra):
    return codex("Bash", {"command": command}, cwd, **extra)


def codex_patch(patch, cwd, **extra):
    return codex("apply_patch", {"command": patch}, cwd, **extra)


def drive(main, payload, monkeypatch, capsys):
    """Run a guard's main() in-process over payload; return its stdout (empty = allow)."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert main() == 0
    return capsys.readouterr().out.strip()


def reason(out):
    """The deny reason in a guard's stdout, asserting the payload shape around it."""
    hook = json.loads(out)["hookSpecificOutput"]
    assert hook["hookEventName"] == "PreToolUse"
    assert hook["permissionDecision"] == "deny"
    return hook["permissionDecisionReason"]
