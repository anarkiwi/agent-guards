"""Tests for the worktree_prune SessionStart hook, over real repos and a bare origin."""

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import hooktest
import worktree_prune

HERE = Path(__file__).resolve().parent


def out(repo, *args):
    proc = subprocess.run(
        ("git", "-C", str(repo)) + args, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def commit(repo, name, content="x"):
    path = Path(repo) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    hooktest.git(repo, "add", name)
    hooktest.git(repo, "commit", "--quiet", "-m", name)
    return out(repo, "rev-parse", "HEAD")


def branches(repo):
    return set(out(repo, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/").split())


def run(monkeypatch, capsys, payload=None):
    stdin = io.StringIO(payload if isinstance(payload, str) else '{"source": "startup"}')
    monkeypatch.setattr(sys, "stdin", stdin)
    assert worktree_prune.main() == 0
    return capsys.readouterr()


@pytest.fixture(name="world")
def world_fixture(repo, tmp_path, monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Hook Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "hook@example.invalid")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    commit(repo, ".gitignore", "*.log\nbuild/\n")
    origin = tmp_path / "origin.git"
    hooktest.git(tmp_path, "clone", "--quiet", "--bare", str(repo), str(origin))
    hooktest.git(repo, "remote", "add", "origin", str(origin))
    hooktest.git(repo, "fetch", "--quiet", "origin")
    session = tmp_path / "session"
    hooktest.git(tmp_path, "clone", "--quiet", str(origin), str(session))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(session))
    return SimpleNamespace(origin=origin, session=session, upstream=repo)


def worktree(world, branch, start="origin/main"):
    path = world.session / ".claude" / "worktrees" / branch
    hooktest.git(world.session, "worktree", "add", "--quiet", "-b", branch, str(path), start)
    return path


def upstream_commit(world, name):
    hooktest.git(world.upstream, "pull", "--quiet", "--ff-only", "origin", "main")
    sha = commit(world.upstream, name)
    hooktest.git(world.upstream, "push", "--quiet", "origin", "HEAD:main")
    return sha


def merged_worktree(world, branch):
    path = worktree(world, branch)
    commit(path, f"{branch}.txt")
    hooktest.git(path, "push", "--quiet", "origin", f"{branch}:main")
    return path


def test_ff_merged_worktree_removed_with_untracked_and_ignored(world, monkeypatch, capsys):
    path = merged_worktree(world, "feat")
    (path / "untracked.txt").write_text("u")
    (path / "debug.log").write_text("i")
    (path / "build" / "deep").mkdir(parents=True)
    (path / "build" / "deep" / "out.o").write_text("o")
    result = run(monkeypatch, capsys)
    assert not path.exists()
    assert branches(world.session) == {"main"}
    assert f"feat: removed (worktree {path})" in result.out
    assert "main: updated" in result.out
    assert out(world.session, "rev-parse", "main") == out(world.session, "rev-parse", "origin/main")
    assert "[1/1] feat: removed" in result.err
    assert out(world.session, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_squash_merged_removed(world, monkeypatch, capsys):
    path = worktree(world, "sq")
    commit(path, "a.txt", "a")
    commit(path, "b.txt", "b")
    hooktest.git(path, "push", "--quiet", "origin", "sq")
    upstream_commit(world, "other.txt")
    hooktest.git(world.upstream, "fetch", "--quiet", "origin")
    hooktest.git(world.upstream, "merge", "--quiet", "--squash", "origin/sq")
    hooktest.git(world.upstream, "commit", "--quiet", "-m", "squash sq")
    hooktest.git(world.upstream, "push", "--quiet", "origin", "HEAD:main")
    upstream_commit(world, "after.txt")
    result = run(monkeypatch, capsys)
    assert not path.exists()
    assert "sq" not in branches(world.session)
    assert "sq: removed" in result.out


def test_partially_merged_squash_kept(world, monkeypatch, capsys):
    path = worktree(world, "part")
    commit(path, "a.txt", "a")
    hooktest.git(path, "push", "--quiet", "origin", "part:main")
    commit(path, "b.txt", "b")
    result = run(monkeypatch, capsys)
    assert path.exists()
    assert "part: kept, not merged into origin/main" in result.out


def test_net_empty_branch_kept(world, monkeypatch, capsys):
    path = worktree(world, "noop")
    commit(path, "tmp.txt")
    hooktest.git(path, "revert", "--quiet", "--no-edit", "HEAD")
    upstream_commit(world, "moved.txt")
    assert "noop: kept, not merged into origin/main" in run(monkeypatch, capsys).out


def test_unmerged_fresh_and_locked_kept(world, monkeypatch, capsys):
    wip = worktree(world, "wip")
    commit(wip, "wip.txt")
    fresh = worktree(world, "fresh")
    locked = merged_worktree(world, "held")
    hooktest.git(world.session, "worktree", "lock", str(locked))
    result = run(monkeypatch, capsys)
    assert wip.exists() and fresh.exists() and locked.exists()
    assert branches(world.session) == {"main", "wip", "fresh", "held"}
    assert "wip: kept, not merged into origin/main" in result.out
    assert "fresh: kept, no commits since it was created" in result.out
    assert "held: kept, worktree locked" in result.out


def test_session_worktree_kept(world, monkeypatch, capsys):
    path = merged_worktree(world, "here")
    (path / "sub").mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(path / "sub"))
    result = run(monkeypatch, capsys)
    assert path.exists() and "here" in branches(world.session)
    assert "here: kept, checked out in the session's or the main worktree" in result.out
    assert out(world.session, "rev-parse", "main") == out(world.session, "rev-parse", "origin/main")


def test_main_worktree_branch_kept(world, monkeypatch, capsys):
    path = merged_worktree(world, "mainwt")
    hooktest.git(path, "checkout", "--quiet", "--detach")
    hooktest.git(world.session, "checkout", "--quiet", "mainwt")
    result = run(monkeypatch, capsys)
    assert "mainwt: kept, checked out in the session's or the main worktree" in result.out
    assert "mainwt" in branches(world.session)


def test_merged_branch_without_worktree_deleted(world, monkeypatch, capsys):
    path = merged_worktree(world, "side")
    hooktest.git(world.session, "worktree", "remove", str(path))
    result = run(monkeypatch, capsys)
    assert "side" not in branches(world.session)
    assert "side: removed (no worktree)" in result.out


def test_vanished_worktree_directory(world, monkeypatch, capsys):
    path = merged_worktree(world, "gone")
    subprocess.run(("rm", "-rf", str(path)), check=True)
    result = run(monkeypatch, capsys)
    assert "gone" not in branches(world.session)
    assert "gone: removed" in result.out


def test_worktree_with_submodule_removed(world, tmp_path, monkeypatch, capsys):
    lib = tmp_path / "lib"
    hooktest.git(tmp_path, "init", "--quiet", str(lib))
    commit(lib, "lib.txt")
    path = merged_worktree(world, "subm")
    hooktest.git(
        path, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "lib"
    )
    hooktest.git(path, "commit", "--quiet", "-m", "lib")
    hooktest.git(path, "push", "--quiet", "origin", "subm:main")
    result = run(monkeypatch, capsys)
    assert not path.exists()
    assert "subm" not in branches(world.session)
    assert "subm: removed" in result.out


def test_main_not_checked_out_fast_forwarded(world, monkeypatch, capsys):
    hooktest.git(world.session, "checkout", "--quiet", "--detach")
    head = out(world.session, "rev-parse", "HEAD")
    sha = upstream_commit(world, "new.txt")
    result = run(monkeypatch, capsys)
    assert out(world.session, "rev-parse", "main") == sha
    assert out(world.session, "rev-parse", "HEAD") == head
    assert f"main: updated {head[:12]} -> {sha[:12]}" in result.out


@pytest.mark.usefixtures("world")
def test_main_up_to_date(monkeypatch, capsys):
    assert "main: up to date with origin/main" in run(monkeypatch, capsys).out


def test_main_ahead_left_alone(world, monkeypatch, capsys):
    sha = commit(world.session, "local.txt")
    result = run(monkeypatch, capsys)
    assert "main: not updated, ahead of origin/main" in result.out
    assert out(world.session, "rev-parse", "main") == sha


@pytest.mark.parametrize("detach", [False, True])
def test_main_diverged_not_forced(world, detach, monkeypatch, capsys):
    sha = commit(world.session, "local.txt")
    if detach:
        hooktest.git(world.session, "checkout", "--quiet", "--detach")
    upstream_commit(world, "remote.txt")
    result = run(monkeypatch, capsys)
    assert "main: not updated, diverged from origin/main" in result.out
    assert out(world.session, "rev-parse", "main") == sha


def test_ff_blocked_by_local_changes(world, monkeypatch, capsys):
    upstream_commit(world, "clash.txt")
    (world.session / "clash.txt").write_text("local")
    result = run(monkeypatch, capsys)
    assert "main: fast-forward to origin/main failed" in result.out
    assert (world.session / "clash.txt").read_text() == "local"


def test_no_local_default_branch(world, monkeypatch, capsys):
    hooktest.git(world.session, "checkout", "--quiet", "--detach")
    hooktest.git(world.session, "branch", "-D", "main")
    assert "main: no local branch to update" in run(monkeypatch, capsys).out


def test_origin_head_absent_falls_back_to_main(world, monkeypatch, capsys):
    hooktest.git(world.session, "remote", "set-head", "origin", "--delete")
    merged_worktree(world, "fb")
    result = run(monkeypatch, capsys)
    assert "fb: removed" in result.out


def test_fetch_failure_reported(world, monkeypatch, capsys):
    merged_worktree(world, "late")
    hooktest.git(world.session, "fetch", "--quiet", "origin")
    hooktest.git(world.session, "remote", "set-url", "origin", str(world.origin) + ".missing")
    result = run(monkeypatch, capsys)
    assert "fetch origin failed" in result.out
    assert "late: removed" in result.out


def test_unrelated_history_kept(world, monkeypatch, capsys):
    tree = out(world.session, "rev-parse", "HEAD^{tree}")
    orphan = out(world.session, "commit-tree", tree, "-m", "orphan")
    hooktest.git(world.session, "branch", "orphan", orphan)
    assert "orphan: kept, not merged" in run(monkeypatch, capsys).out


def test_no_origin(repo, monkeypatch, capsys):
    hooktest.git(repo, "commit", "--quiet", "--allow-empty", "-m", "root")
    path = repo / ".claude" / "worktrees" / "feat"
    hooktest.git(repo, "worktree", "add", "--quiet", "-b", "feat", str(path))
    commit(path, "f.txt")
    hooktest.git(repo, "merge", "--quiet", "--ff-only", "feat")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    result = run(monkeypatch, capsys)
    assert "no origin remote: judging against local main" in result.out
    assert "feat: removed" in result.out
    assert not path.exists()


def test_unresolvable_default(repo, monkeypatch, capsys):
    hooktest.git(repo, "checkout", "--quiet", "-b", "trunk")
    hooktest.git(repo, "commit", "--quiet", "--allow-empty", "-m", "root")
    hooktest.git(repo, "branch", "keep")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    result = run(monkeypatch, capsys)
    assert "cannot resolve the default branch main: nothing pruned" in result.out
    assert branches(repo) == {"trunk", "keep"}


def test_not_a_repo_silent(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    result = run(monkeypatch, capsys)
    assert result.out == "" and result.err == ""


@pytest.mark.parametrize("payload", ["", "not json", "[1, 2]"])
def test_bad_stdin_tolerated(world, payload, monkeypatch, capsys):
    merged_worktree(world, "feat")
    assert "feat: removed" in run(monkeypatch, capsys, payload).out


def test_payload_cwd_used_without_project_dir(world, monkeypatch, capsys):
    merged_worktree(world, "feat")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    result = run(monkeypatch, capsys, f'{{"cwd": "{world.session}"}}')
    assert "feat: removed" in result.out


def test_no_project_falls_back_to_process_cwd(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    result = run(monkeypatch, capsys, "{}")
    assert result.out == "" and result.err == ""


def test_git_timeout_reported_as_failure(monkeypatch):
    def hang(*_args, **kwargs):
        raise subprocess.TimeoutExpired("git", kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", hang)
    ok, stdout, stderr = worktree_prune.git(".", "fetch")
    assert not ok and stdout == "" and "timed out" in stderr


def test_unexpected_error_does_not_fail_session(world, monkeypatch, capsys):
    def boom(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(worktree_prune, "verdict", boom)
    worktree(world, "x")
    result = run(monkeypatch, capsys)
    assert "aborted: RuntimeError('boom')" in result.out


def test_branch_deletion_failure_reported(world, monkeypatch, capsys):
    merged_worktree(world, "stuck")
    real = worktree_prune.git

    def refuse(repo, *args, env=None):
        if args[:1] == ("branch",):
            return False, "", "error: refused"
        return real(repo, *args, env=env)

    monkeypatch.setattr(worktree_prune, "git", refuse)
    assert "stuck: branch deletion failed: error: refused" in run(monkeypatch, capsys).out


def test_surviving_directory_reported(world, monkeypatch, capsys):
    path = merged_worktree(world, "sticky")
    monkeypatch.setattr(worktree_prune.shutil, "rmtree", lambda *_a, **_k: None)
    real = worktree_prune.git

    def keep_dir(repo, *args, env=None):
        if args[:2] == ("worktree", "remove"):
            return False, "", "fatal: cannot remove"
        return real(repo, *args, env=env)

    monkeypatch.setattr(worktree_prune, "git", keep_dir)
    result = run(monkeypatch, capsys)
    assert "sticky: worktree removal failed: fatal: cannot remove" in result.out
    assert path.exists() and "sticky" in branches(world.session)


def test_script_entrypoint(world):
    path = merged_worktree(world, "feat")
    proc = subprocess.run(
        (sys.executable, str(HERE / "worktree_prune.py")),
        input='{"hook_event_name": "SessionStart", "source": "startup"}',
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "CLAUDE_PROJECT_DIR": str(world.session)},
    )
    assert proc.returncode == 0
    assert "feat: removed" in proc.stdout and "[1/1] feat" in proc.stderr
    assert not path.exists()


def codex_start(cwd, **extra):
    return json.dumps(
        {
            "session_id": "0199a000-0000-7000-8000-000000000000",
            "transcript_path": f"{cwd}/.codex/rollout.jsonl",
            "cwd": str(cwd),
            "hook_event_name": "SessionStart",
            "model": "gpt-5-codex",
            "source": "startup",
            **extra,
        }
    )


def test_codex_session_start_uses_agent_project_dir(world, tmp_path, monkeypatch, capsys):
    path = merged_worktree(world, "feat")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    monkeypatch.setenv("AGENT_PROJECT_DIR", str(world.session))
    result = run(monkeypatch, capsys, codex_start(tmp_path))
    assert "feat: removed" in result.out and not path.exists()


def test_codex_session_start_uses_payload_cwd(world, monkeypatch, capsys):
    merged_worktree(world, "feat")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    assert "feat: removed" in run(monkeypatch, capsys, codex_start(world.session)).out
