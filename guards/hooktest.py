"""Fixtures and helpers shared by the guard tests: a throwaway repo and the hook payloads."""

import io
import json
import os
import subprocess
import sys

import pytest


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
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "--quiet", "--initial-branch=main")
    git(path, "config", "user.email", "hook@example.invalid")
    git(path, "config", "user.name", "Hook Test")
    return path


@pytest.fixture(name="project_env", autouse=True)
def project_env_fixture(monkeypatch):
    """Clear the project directory variables, so the host session's never leak into a test."""
    for name in ("CLAUDE_PROJECT_DIR", "AGENT_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)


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
