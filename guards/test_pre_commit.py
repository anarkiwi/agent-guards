"""Tests for pre_commit.py, in-process and as the hook real git runs."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import pre_commit
import pre_merge_commit
from hooktest import git, own_hook, shim, stage

HERE = Path(__file__).resolve().parent
BAD_PY = "def f( a ):\n  return  a\n"
GOOD_PY = "def f(a):\n    return a\n"
DATED = "# added 2024-05-01\nx = 1\n"
BLACK = "this commit would record unformatted files"


@pytest.fixture(name="hooked")
def hooked_fixture(repo, tmp_path, monkeypatch):
    """The repo, with every git command run from here using the shim as its hooks path."""
    hooks = tmp_path / "git-hooks"
    hooks.mkdir()
    shim(hooks / "pre-commit", f'exec {sys.executable} {HERE / "pre_commit.py"} "$@"')
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(hooks))
    return repo


def shell(command, cwd):
    return subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True, check=False)


def run_main(repo, monkeypatch, capsys, argv=()):
    monkeypatch.chdir(repo)
    status = pre_commit.main(list(argv))
    return status, capsys.readouterr().err


def test_unformatted_staged_file_fails(repo, monkeypatch, capsys):
    stage(repo, "bad.py", BAD_PY)
    status, err = run_main(repo, monkeypatch, capsys)
    assert status == 1
    assert BLACK in err and "Fix: black bad.py" in err


def test_formatted_staged_file_passes(repo, monkeypatch, capsys):
    stage(repo, "good.py", GOOD_PY)
    status, err = run_main(repo, monkeypatch, capsys)
    assert status == 0
    assert "1 staged file(s) pass" in err


def test_durable_comment_finding_fails(repo, monkeypatch, capsys):
    stage(repo, "dated.py", DATED)
    status, err = run_main(repo, monkeypatch, capsys)
    assert status == 1
    assert "dated.py:1: a date" in err


def test_both_findings_reported(repo, monkeypatch, capsys):
    stage(repo, "bad.py", BAD_PY)
    stage(repo, "dated.py", DATED)
    status, err = run_main(repo, monkeypatch, capsys)
    assert status == 1
    assert BLACK in err and "a date" in err


def test_nothing_staged_passes_silently(repo, monkeypatch, capsys):
    assert run_main(repo, monkeypatch, capsys) == (0, "")


def test_unchecked_suffix_passes(repo, monkeypatch, capsys):
    stage(repo, "notes.md", "added 2024-05-01\n")
    assert run_main(repo, monkeypatch, capsys)[0] == 0


def test_missing_formatter_fails_with_install_message(repo, tmp_path, monkeypatch, capsys):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").symlink_to(subprocess.check_output(["which", "git"], text=True).strip())
    stage(repo, "good.py", GOOD_PY)
    monkeypatch.setenv("PATH", str(bin_dir))
    status, err = run_main(repo, monkeypatch, capsys)
    assert status == 1
    assert "black is not installed -- install it, do not skip the check" in err


@pytest.mark.parametrize("body, status", [("exit 3", 3), ("exit 0", 0)])
def test_repo_hook_is_chained(repo, monkeypatch, capsys, body, status):
    stage(repo, "good.py", GOOD_PY)
    own_hook(repo, body)
    assert run_main(repo, monkeypatch, capsys)[0] == status


def test_repo_hook_gets_the_arguments(repo, tmp_path, monkeypatch, capsys):
    out = tmp_path / "args"
    own_hook(repo, f'echo "$@" > {out}')
    assert run_main(repo, monkeypatch, capsys, ["a", "b"])[0] == 0
    assert out.read_text() == "a b\n"


def test_repo_hook_not_run_after_a_finding(repo, tmp_path, monkeypatch, capsys):
    out = tmp_path / "ran"
    own_hook(repo, f"touch {out}")
    stage(repo, "bad.py", BAD_PY)
    assert run_main(repo, monkeypatch, capsys)[0] == 1
    assert not out.exists()


def test_non_executable_repo_hook_ignored(repo, monkeypatch, capsys):
    own_hook(repo, "exit 3").chmod(0o644)
    assert run_main(repo, monkeypatch, capsys)[0] == 0


def test_outside_a_repo_passes(tmp_path, monkeypatch, capsys):
    assert run_main(tmp_path, monkeypatch, capsys) == (0, "")


def test_real_commit_of_unformatted_file_fails(hooked):
    stage(hooked, "bad.py", BAD_PY)
    proc = shell("git commit -q -m t", hooked)
    assert proc.returncode != 0
    assert BLACK in proc.stderr
    assert shell("git rev-parse --verify -q HEAD", hooked).returncode != 0


def test_real_commit_of_formatted_file_passes(hooked):
    stage(hooked, "good.py", GOOD_PY)
    assert shell("git commit -q -m t", hooked).returncode == 0


def committed_base(repo):
    stage(repo, "a.py", GOOD_PY)
    stage(repo, "b.py", GOOD_PY)
    assert shell("git commit -q -m base", repo).returncode == 0


@pytest.mark.parametrize("command", ["git commit -q -am t", "git commit -q -m t a.py"])
def test_real_commit_of_worktree_content_checked(hooked, command):
    committed_base(hooked)
    (hooked / "a.py").write_text(BAD_PY)
    proc = shell(command, hooked)
    assert proc.returncode != 0 and "a.py" in proc.stderr


def test_real_pathspec_commit_ignores_other_staged_files(hooked):
    committed_base(hooked)
    stage(hooked, "a.py", BAD_PY)
    (hooked / "b.py").write_text(GOOD_PY + "\n\ny = 1\n")
    assert shell("git commit -q -m t b.py", hooked).returncode == 0


@pytest.mark.parametrize(
    "command",
    [
        "bash -c 'git add a.py && git commit -q -m t'",
        "VAR=x git add a.py && VAR=x git commit -q -m t",
        "cd {repo}\ngit add a.py\ngit commit -q -m t",
        "git add a.py && git commit -q -m t",
        "env git add a.py; timeout 60 nice git commit -q -m t",
        "echo a.py | xargs git add && sh -c 'git commit -q -m t'",
        'D={repo}; git -C "$D" add a.py && git -C "$D" commit -q -m t',
    ],
)
def test_every_bypass_route_blocked_at_commit_time(hooked, tmp_path, command):
    (hooked / "a.py").write_text(BAD_PY)
    proc = shell(command.format(repo=hooked), tmp_path if "{repo}" in command else hooked)
    assert proc.returncode != 0
    assert BLACK in proc.stderr


def test_real_commit_after_unstaging_the_bad_file_passes(hooked):
    stage(hooked, "a.py", BAD_PY)
    (hooked / "b.py").write_text(GOOD_PY)
    proc = shell("git rm -q --cached a.py && git add b.py && git commit -q -m t", hooked)
    assert proc.returncode == 0, proc.stderr


def test_real_repo_hook_chained(hooked):
    stage(hooked, "good.py", GOOD_PY)
    own_hook(hooked, "echo own hook refuses >&2; exit 1")
    proc = shell("git commit -q -m t", hooked)
    assert proc.returncode != 0 and "own hook refuses" in proc.stderr
    own_hook(hooked, "exit 0")
    assert shell("git commit -q -m t", hooked).returncode == 0


def test_real_commit_in_a_linked_worktree(hooked):
    stage(hooked, "good.py", GOOD_PY)
    assert shell("git commit -q -m base", hooked).returncode == 0
    linked = hooked / ".claude" / "worktrees" / "wt"
    git(hooked, "worktree", "add", "-q", "-b", "wt", str(linked))
    own_hook(hooked, "echo own hook ran >&2")
    stage(linked, "bad.py", BAD_PY)
    proc = shell("git commit -q -m t", linked)
    assert proc.returncode != 0 and BLACK in proc.stderr
    stage(linked, "bad.py", GOOD_PY)
    proc = shell("git commit -q -m t", linked)
    assert proc.returncode == 0 and "own hook ran" in proc.stderr
    assert os.path.isdir(linked)


def merged_side(repo):
    """main and side both change base.py; side also adds unformatted work, merged unchanged."""
    stage(repo, "base.py", GOOD_PY)
    git(repo, "commit", "-qm", "base")
    git(repo, "checkout", "-qb", "side")
    stage(repo, "base.py", GOOD_PY + "\n\nY = 1\n")
    stage(repo, "upstream.py", BAD_PY)
    git(repo, "commit", "-qm", "side")
    git(repo, "checkout", "-q", "main")
    stage(repo, "base.py", "X = 0\n\n\n" + GOOD_PY)
    git(repo, "commit", "-qm", "main")
    shell("git merge -q --no-commit side", repo)


def test_concluding_a_merge_skips_files_taken_from_merge_head(repo, monkeypatch, capsys):
    merged_side(repo)
    status, err = run_main(repo, monkeypatch, capsys)
    assert status == 0, err
    assert "1 staged file(s) pass" in err


@pytest.mark.parametrize(
    "action, status", [("merge side", 0), ("merge --no-ff -m x side", 0), ("pull", 1)]
)
def test_pre_merge_commit_names_merged_parents_from_reflog_action(
    repo, monkeypatch, capsys, action, status
):
    merged_side(repo)
    monkeypatch.setenv("GIT_REFLOG_ACTION", action)
    monkeypatch.chdir(repo)
    assert pre_merge_commit.main([]) == status
    err = capsys.readouterr().err
    assert ("agent-guards pre-merge-commit: 1 staged file(s) pass" in err) is (status == 0)


def test_black_other_than_ci_fails_the_commit(repo, monkeypatch, capsys):
    workflow = repo / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "jobs:\n  j:\n    steps:\n      - run: pip install black==1.0\n      - run: black .\n"
    )
    stage(repo, "good.py", GOOD_PY)
    status, err = run_main(repo, monkeypatch, capsys)
    assert status == 1
    assert "uses black 1.0" in err and "Fix: pip install black==1.0" in err
