"""Tests for git_wrapper.py, in-process against real git config in throwaway repos."""

import os

import pytest

import git_wrapper
from hooktest import git


@pytest.fixture(name="hooks")
def hooks_fixture(stack, tmp_path, monkeypatch):
    monkeypatch.chdir(stack)
    return str(tmp_path / "git-hooks")


def refused(hooks, *args):
    return git_wrapper.refusal(hooks, list(args))


@pytest.mark.parametrize(
    "args, context, index",
    [
        (["status"], [], 0),
        (["-C", "d", "-c", "a.b=c", "status"], ["-C", "d", "-c", "a.b=c"], 4),
        (["--git-dir=x", "--work-tree", "w", "log"], ["--git-dir=x", "--work-tree", "w"], 3),
        (["--bare", "-p", "--no-pager", "log"], ["--bare"], 3),
        (["--config-env=core.x=V", "log"], ["--config-env=core.x=V"], 1),
        (["--exec-path", "--super-prefix", "p/", "log"], [], 3),
        (["--version"], [], 1),
    ],
)
def test_split_globals(args, context, index):
    assert git_wrapper.split_globals(args) == (context, index)


@pytest.mark.parametrize(
    "args",
    [
        ["status"],
        ["commit", "-m", "--no-verify"],
        ["commit", "-m", "n"],
        ["merge", "--no-verify-signatures", "x"],
        ["merge", "-n", "x"],
        ["push", "origin", "--", "--no-verify"],
        ["config", "--get", "core.hooksPath"],
        ["config", "--system", "core.hooksPath"],
        ["config", "--unset", "core.hooksPath"],
        ["config", "--global", "--unset", "core.hooksPath"],
        ["config", "user.name", "x"],
        ["config", "--edit"],
        ["config", "--rename-section", "a", "b"],
        ["config", "alias.st", "status -s"],
        ["config", "alias.empty", ""],
        ["config", "alias.broken", "'unbalanced"],
        ["config", "include.path", "missing.cfg"],
        ["update-ref", "refs/heads/x", "HEAD"],
        ["update-ref", "-d", "refs/tags/x"],
        ["update-ref", "--stdin"],
        ["tag", "-d", "v1"],
        ["tag", "v1"],
        ["tag", "-a", "-m", "msg", "v1", "HEAD"],
        ["-C", "/nonexistent", "commit", "-n"],
    ],
)
def test_allowed(hooks, args):
    git(os.getcwd(), "commit", "-q", "--allow-empty", "-m", "base")
    assert refused(hooks, *args) is None


@pytest.mark.parametrize(
    "args, words",
    [
        (["commit", "-n"], "would skip the commit hooks"),
        (["commit", "-qanm", "x"], "`git commit -n`"),
        (["commit", "--no-veri"], "`git commit --no-veri`"),
        (["push", "--no-verify"], "`git push --no-verify`"),
        (["-c", "core.hooksPath=/dev/null", "status"], "'/dev/null' (command command line:)"),
        (["-c", "core.hooksPath", "status"], "core.hooksPath is None"),
        (["-c", "alias.ci=commit -n", "ci"], "`git commit -n`"),
        (["-c", "alias.a=b", "-c", "alias.b=commit --no-verify", "a"], "--no-verify"),
        (["-c", "alias.s=!git commit -n", "s"], "shell alias"),
        (["-c", "alias.s=!git -c core.hookspath=x commit", "s"], "shell alias"),
        (["config", "core.hooksPath", "/dev/null"], "setting core.hooksPath"),
        (["config", "--add", "CORE.HOOKSPATH", "/x"], "setting core.hooksPath"),
        (["config", "--system", "--unset", "core.hooksPath"], "unsetting the system"),
        (["config", "alias.x", "!echo"], "shell aliases"),
        (["config", "--replace-all", "alias.x", "commit -n"], "skips the commit hooks"),
        (["config", "alias.x", "-c core.hooksPath=/x commit"], "would change core.hooksPath"),
        (["update-ref", "-m", "m", "refs/remotes/o/x", "HEAD"], "refs/remotes/o/x"),
        (["update-ref", "refs/tags/x", "HEAD"], "refs/tags/x"),
    ],
)
def test_refused(hooks, args, words):
    git(os.getcwd(), "commit", "-q", "--allow-empty", "-m", "base")
    reason = refused(hooks, *args)
    assert reason and words in reason
    assert "managed by the container" in reason


def test_hooks_path_of_ours_with_tilde_and_trailing_slash(hooks, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert refused(hooks, "-c", "core.hooksPath=~/git-hooks/", "status") is None
    assert refused(hooks, "config", "core.hooksPath", hooks + "/") is None


def test_alias_loop_is_bounded(hooks):
    assert refused(hooks, "-c", "alias.a=a", "a") is None
    assert refused(hooks, "-c", "alias.a=", "a") is None
    assert refused(hooks, "-c", "alias.a='x", "a") is None
    assert refused(hooks, "-c", "alias.a=!echo hi", "a") is None


def test_unset_hooks_path_refused_outside_throwaway_repos(hooks, monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    assert refused(hooks, "status") is None
    monkeypatch.setattr(git_wrapper, "THROWAWAY", str(tmp_path / "elsewhere"))
    assert "core.hooksPath is not set" in refused(hooks, "status")
    assert refused(hooks, "-C", str(tmp_path), "status") is None


@pytest.mark.parametrize(
    "scope, where",
    [
        ([], "{git}/../x.cfg"),
        (["--worktree"], "{git}/../x.cfg"),
        (["--file", "{tmp}/sub/c"], "{tmp}/sub/../x.cfg"),
        (["--global"], "{tmp}/../x.cfg"),
        (["--system"], "/etc/../x.cfg"),
    ],
)
@pytest.mark.usefixtures("hooks")
def test_include_target_resolved_like_git(monkeypatch, tmp_path, scope, where):
    monkeypatch.setenv("HOME", str(tmp_path))
    git_dir = os.path.realpath(os.path.join(os.getcwd(), ".git"))
    args = [s.format(tmp=tmp_path) for s in scope]
    change = git_wrapper.shared().config_change([*args, "include.path", "../x.cfg"])
    expected = where.format(git=git_dir, tmp=tmp_path)
    assert git_wrapper.include_target([], change) == expected


def test_include_setting_hooks_path_refused(hooks, tmp_path):
    (tmp_path / "x.cfg").write_text("[core]\n\thooksPath = /dev/null\n")
    for key in ("include.path", "includeIf.gitdir:/x/.path"):
        reason = refused(hooks, "config", key, str(tmp_path / "x.cfg"))
        assert "sets core.hooksPath" in reason
    assert refused(hooks, "config", "include.path", "~/other.cfg") is None


def test_tagging_a_dangling_commit_refused(hooks):
    git(os.getcwd(), "commit", "-q", "--allow-empty", "-m", "base")
    tree = git_wrapper.real_git([], "write-tree").stdout.strip()
    dangling = git_wrapper.real_git([], "commit-tree", tree, "-m", "x").stdout.strip()
    assert "a commit no branch holds" in refused(hooks, "tag", "t", dangling)
    assert refused(hooks, "tag", "-l", "t", dangling) is None


@pytest.mark.usefixtures("hooks")
def test_unreadable_config_lets_git_report_it():
    assert git_wrapper.configured(["-C", "/nonexistent"], "status") is None


def test_main_execs_the_real_git(hooks, monkeypatch):
    calls = []
    monkeypatch.setattr(os, "execv", lambda path, argv: calls.append((path, argv)))
    assert git_wrapper.main([hooks, "status", "-s"]) == 0
    assert calls == [("/usr/bin/git", ["git", "status", "-s"])]


def test_main_refuses_without_exec(hooks, monkeypatch, capsys):
    monkeypatch.setattr(os, "execv", lambda *_: pytest.fail("exec on refusal"))
    monkeypatch.setattr(git_wrapper.sys, "argv", ["git_wrapper.py", hooks, "commit", "-n"])
    assert git_wrapper.main() == 1
    assert capsys.readouterr().err.startswith("agent-guards git: refused: ")
