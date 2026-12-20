"""Tests for the worktree_guard PreToolUse guard."""

import io
import subprocess
import sys
import tempfile

import pytest

import hooktest
import worktree_guard
from hooktest import bash, reason


@pytest.fixture(name="session")
def session_fixture(repo, monkeypatch):
    hooktest.git(repo, "commit", "--quiet", "--allow-empty", "-m", "root")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    return repo


def run(payload, monkeypatch, capsys):
    return hooktest.drive(worktree_guard.main, payload, monkeypatch, capsys)


@pytest.mark.parametrize(
    "command",
    [
        "git worktree add ../elsewhere",
        "git worktree add -b feat ../elsewhere main",
        "git worktree add --lock --reason why /tmp/elsewhere",
        "git worktree add -- ../elsewhere",
        "cd .. && git worktree add elsewhere",
        "git -C .. worktree add elsewhere",
        "git worktree add .claude/worktrees/../../../elsewhere",
        "git worktree move .claude/worktrees/a ../elsewhere",
        "git fetch && git worktree add ok/a && git worktree add ../elsewhere",
        "GIT_TRACE=1 git worktree add ../elsewhere",
        "env -u X timeout 30 nice -n 5 git worktree add ../elsewhere",
        "git fetch\ngit worktree add ok/a\ngit worktree add ../elsewhere",
        "cd ..\ngit worktree add elsewhere",
        "pushd .. && git worktree add elsewhere",
        "env -C .. git worktree add elsewhere",
    ],
)
def test_outside_denied(session, command, monkeypatch, capsys):
    detail = reason(run(bash(command, session), monkeypatch, capsys))
    assert f"inside the session's repo ({session})" in detail
    assert str(session.parent / "elsewhere") in detail or "/tmp/elsewhere" in detail
    assert "ok/a" not in detail


@pytest.mark.parametrize(
    "command",
    [
        "git worktree add .claude/worktrees/feat",
        "git worktree add -b feat .claude/worktrees/feat origin/main",
        "cd sub && git worktree add ../.claude/worktrees/feat",
        "git worktree move ../somewhere .claude/worktrees/feat",
        "git worktree list",
        "git worktree remove ../elsewhere",
        "git worktree add -b feat",
        "git worktree",
        "git status",
        "echo git worktree add ../elsewhere",
        "git worktree add 'unterminated",
    ],
)
def test_inside_or_unrelated_allowed(session, command, monkeypatch, capsys):
    assert run(bash(command, session), monkeypatch, capsys) == ""


def test_symlink_escape_denied(session, tmp_path, monkeypatch, capsys):
    (tmp_path / "outside").mkdir()
    (session / "link").symlink_to(tmp_path / "outside")
    assert reason(run(bash("git worktree add link/feat", session), monkeypatch, capsys))


def test_boundary_is_main_worktree(session, monkeypatch, capsys):
    linked = session / ".claude" / "worktrees" / "a"
    hooktest.git(session, "worktree", "add", "--quiet", "-b", "a", str(linked))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(linked))
    assert run(bash("git worktree add ../b", linked), monkeypatch, capsys) == ""
    assert reason(run(bash("git worktree add ../../../../b", linked), monkeypatch, capsys))


def test_project_outside_repo_allowed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    assert run(bash("git worktree add /elsewhere", tmp_path), monkeypatch, capsys) == ""


def test_payload_cwd_used_without_project_dir(session, monkeypatch, capsys):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    assert reason(run(bash("git worktree add ../x", session), monkeypatch, capsys))


@pytest.mark.usefixtures("session")
def test_non_bash_and_bad_payload_allowed(monkeypatch, capsys):
    payload = {"tool_name": "Write", "tool_input": {"file_path": "../x"}}
    assert run(payload, monkeypatch, capsys) == ""
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert worktree_guard.main() == 0
    assert capsys.readouterr().out == ""


def test_script_entrypoint(session):
    proc = subprocess.run(
        [sys.executable, worktree_guard.__file__],
        input='{"tool_name": "Bash", "tool_input": {"command": "git worktree add ../x"}}',
        capture_output=True,
        text=True,
        check=True,
        cwd=session,
        env={"CLAUDE_PROJECT_DIR": str(session), "PATH": "/usr/bin:/bin"},
    )
    assert reason(proc.stdout)


def make_repo(path):
    path.mkdir(parents=True)
    hooktest.git(path, "init", "--quiet", "--initial-branch=main")
    hooktest.git(path, "config", "user.email", "hook@example.invalid")
    hooktest.git(path, "config", "user.name", "Hook Test")
    hooktest.git(path, "commit", "--quiet", "--allow-empty", "-m", "root")
    return path


@pytest.fixture(name="other")
def other_fixture(session, monkeypatch):
    monkeypatch.setattr(worktree_guard, "SCRATCH", str(session.parent))
    return make_repo(session.parent / "other")


@pytest.mark.parametrize(
    "command",
    [
        "git -C ../other worktree add .claude/worktrees/x",
        "git -C ../other worktree add {other}/.claude/worktrees/x",
        "cd ../other && git worktree add .claude/worktrees/x",
        "cd ../other && git worktree move .claude/worktrees/a .claude/worktrees/b",
    ],
)
def test_other_repo_inside_own_checkout_allowed(session, other, command, monkeypatch, capsys):
    payload = bash(command.format(other=other), session)
    assert run(payload, monkeypatch, capsys) == ""


@pytest.mark.parametrize(
    "command, place",
    [
        ("git -C ../other worktree add {session}/.claude/worktrees/x", "other"),
        ("cd ../other && git worktree add ../repo/x", "other"),
        ("cd ../other && git worktree add ../elsewhere", "other"),
        ("git worktree add ../elsewhere && git -C ../other worktree add y", "session"),
    ],
)
def test_other_repo_misplaced_denied(other, command, place, monkeypatch, capsys):
    session = other.parent / "repo"
    payload = bash(command.format(session=session), session)
    detail = reason(run(payload, monkeypatch, capsys))
    expected = other if place == "other" else session
    assert f"place it under {expected}/.claude/worktrees/<branch>" in detail
    assert "  ->  " in detail and f"{other}/y" not in detail


def test_other_repo_outside_scratch_denied(session, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(worktree_guard, "SCRATCH", str(tmp_path / "scratch"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    other = make_repo(tmp_path / "other")
    payload = bash("git -C ../other worktree add .claude/worktrees/x", session)
    detail = reason(run(payload, monkeypatch, capsys))
    assert f"nowhere: {other} is not under {tmp_path / 'scratch'} or {tmp_path / 'temp'}" in detail


@pytest.mark.parametrize(
    "command, allowed",
    [
        ("git -C ../other worktree add .claude/worktrees/x", True),
        ("git -C ../other worktree add ../elsewhere", False),
    ],
)
def test_throwaway_repo_under_temp_dir(session, monkeypatch, capsys, command, allowed):
    monkeypatch.setattr(worktree_guard, "SCRATCH", str(session.parent / "scratch"))
    monkeypatch.setattr(tempfile, "tempdir", str(session.parent))
    make_repo(session.parent / "other")
    out = run(bash(command, session), monkeypatch, capsys)
    assert (out == "") is allowed


def test_other_repo_nested_in_session_denied(session, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(worktree_guard, "SCRATCH", str(tmp_path))
    nested = make_repo(session / "nested")
    payload = bash("cd nested && git worktree add .claude/worktrees/x", session)
    detail = reason(run(payload, monkeypatch, capsys))
    assert f"nowhere: {nested} is inside the session's repo" in detail


def test_unknown_repo_falls_back_to_session_rule(session, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(worktree_guard, "SCRATCH", str(tmp_path))
    assert run(bash("git -C missing worktree add ../x", session), monkeypatch, capsys) == ""
    detail = reason(run(bash("git -C missing worktree add ../../x", session), monkeypatch, capsys))
    assert f"inside the session's repo ({session})" in detail


def test_codex_agent_project_dir_bounds_worktrees(session, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    other = make_repo(tmp_path / "other")
    monkeypatch.setenv("AGENT_PROJECT_DIR", str(session))
    payload = hooktest.codex_bash("git worktree add ../x", session, workspace_roots=[str(other)])
    assert f"inside the session's repo ({session})" in reason(run(payload, monkeypatch, capsys))
    inside = hooktest.codex_bash("git worktree add .claude/worktrees/x", session)
    assert run(inside, monkeypatch, capsys) == ""


def test_codex_workspace_root_beats_call_cwd(session, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    monkeypatch.setattr(worktree_guard, "SCRATCH", str(tmp_path))
    other = make_repo(tmp_path / "other")
    command = f"git -C {other} worktree add {session}/.claude/worktrees/x"
    payload = hooktest.codex_bash(command, other, workspace_roots=[str(session)])
    detail = reason(run(payload, monkeypatch, capsys))
    assert f"inside the session's repo ({session})" in detail
    assert f"place it under {other}/.claude/worktrees/<branch>" in detail


@pytest.mark.parametrize(
    "command",
    [
        'cd "$(cat f)" && git worktree add .claude/worktrees/a',
        'git -C "$R" worktree add .claude/worktrees/a',
        'git worktree add "$WT"',
    ],
)
def test_expanded_location_denied(session, command, monkeypatch, capsys):
    detail = reason(run(bash(command, session), monkeypatch, capsys))
    assert "nowhere it can be checked" in detail


def test_popd_returns_to_the_session(session, monkeypatch, capsys):
    command = "pushd .. && popd && git worktree add .claude/worktrees/a"
    assert run(bash(command, session), monkeypatch, capsys) == ""


@pytest.mark.parametrize("command", ["pushd && git worktree add x", "popd\ngit worktree add x"])
def test_unknown_stack_location_denied(session, command, monkeypatch, capsys):
    assert "nowhere it can be checked" in reason(run(bash(command, session), monkeypatch, capsys))


def test_absolute_cd_after_an_expansion_is_checked(session, monkeypatch, capsys):
    command = f'cd "$X" && cd {session} && git worktree add .claude/worktrees/a'
    assert run(bash(command, session), monkeypatch, capsys) == ""
