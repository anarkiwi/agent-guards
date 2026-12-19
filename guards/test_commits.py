"""Tests for the shared git-commit parsing behind the PreToolUse guards."""

import io
import json
import os
import sys

import pytest

import commits
from hooktest import bash, git, stage

INDEXED = "indexed\n"
WORKTREE = "worktree\n"


def harvest(command, cwd, *wanted):
    """Return [(repo_root, {path: text})] for every commit the command would run."""
    return [
        (root, {path: content.decode() for path, content in contents.items()})
        for root, contents in commits.committed(bash(command, cwd), *wanted)
    ]


def only(command, cwd, *wanted):
    """Return {path: text} for a command holding exactly one commit."""
    found = harvest(command, cwd, *wanted)
    assert len(found) == 1
    return found[0][1]


def test_segments_splits_on_separators():
    assert list(commits.segments("a b && c; d | e")) == [["a", "b"], ["c"], ["d"], ["e"]]


def test_segments_drops_unparsable_command():
    assert not list(commits.segments("git commit -m 'oops"))


COMMITS = [
    ("git commit", "/w", False, []),
    ("git commit -m msg", "/w", False, []),
    ("git commit -m msg a.py", "/w", False, ["a.py"]),
    ("git commit --message=wip a.py", "/w", False, ["a.py"]),
    ("git commit --message wip a.py", "/w", False, ["a.py"]),
    ("git commit -qam msg", "/w", True, []),
    ("git commit -a", "/w", True, []),
    ("git commit --all", "/w", True, []),
    ("git commit --amend --no-edit", "/w", False, []),
    ("git commit -mmsg a.py", "/w", False, ["a.py"]),
    ("git commit --file notes.txt a.py", "/w", False, ["a.py"]),
    ("git commit -m msg -- --amend", "/w", False, ["--amend"]),
    ("git commit -- a.py b.cc", "/w", False, ["a.py", "b.cc"]),
    ("/usr/bin/git commit -m msg", "/w", False, []),
    ("git -C sub commit -m msg", "/w/sub", False, []),
    ("git -C /elsewhere commit -a", "/elsewhere", True, []),
    ("git -c user.name=x commit -m msg", "/w", False, []),
    ("git --git-dir=/w/.git commit -m msg", "/w", False, []),
]


@pytest.mark.parametrize("command,repo,all_flag,pathspec", COMMITS)
def test_parse_commit(command, repo, all_flag, pathspec):
    segment = next(commits.segments(command))
    assert commits.parse_commit(segment, "/w") == (repo, all_flag, pathspec)


@pytest.mark.parametrize("command", ["git status", "ls", "gitk commit", "cd /w"])
def test_parse_commit_rejects_non_commits(command):
    segment = next(commits.segments(command))
    assert commits.parse_commit(segment, "/w") is None


def test_parse_commit_rejects_empty_segment():
    assert commits.parse_commit([], "/w") is None


@pytest.mark.parametrize(
    "base,path,expected",
    [
        ("/w", "sub", "/w/sub"),
        ("/w", "/abs/dir", "/abs/dir"),
        ("/w/a", "../b", "/w/b"),
        ("/w", ".", "/w"),
    ],
)
def test_resolve(base, path, expected):
    assert commits.resolve(base, path) == expected


def test_resolve_expands_home():
    assert commits.resolve("/w", "~/x") == os.path.join(os.path.expanduser("~"), "x")


def test_git_helper_returns_none_on_failure(repo):
    assert commits.git(str(repo), "rev-parse", "--verify", "--quiet", "HEAD") is None
    assert commits.git(str(repo), "rev-parse", "--show-toplevel", text=True) is not None


def test_git_helper_returns_none_when_git_is_missing(repo, monkeypatch):
    def missing(*_args, **_kwargs):
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(commits.subprocess, "run", missing)
    assert commits.git(str(repo), "rev-parse", "--show-toplevel", text=True) is None


def test_commit_contents_prefers_index_unless_all(repo):
    stage(repo, "m.py", INDEXED)
    (repo / "m.py").write_text(WORKTREE)
    assert commits.commit_contents(str(repo), False, []) == {"m.py": INDEXED.encode()}
    assert commits.commit_contents(str(repo), True, []) == {"m.py": WORKTREE.encode()}


def test_commit_contents_omits_deleted_pathspec_entry(repo):
    stage(repo, "gone.py", INDEXED)
    git(repo, "commit", "--quiet", "-m", "base")
    (repo / "gone.py").write_text(WORKTREE)
    (repo / "gone.py").unlink()
    assert not commits.commit_contents(str(repo), False, ["gone.py"])


def test_payload_parses_stdin(monkeypatch):
    event = bash("git commit -m wip", "/w")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    assert commits.payload() == event


@pytest.mark.parametrize("text", ["", "{not json", "[1, 2", "null}"])
def test_payload_returns_none_on_bad_stdin(text, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    assert commits.payload() is None


@pytest.mark.parametrize(
    "event",
    [
        None,
        {},
        {"tool_name": "Write", "tool_input": {"file_path": "m.py", "content": INDEXED}},
        {"tool_name": "Bash", "tool_input": {}},
    ],
)
def test_committed_ignores_events_without_a_bash_command(event, repo):
    stage(repo, "m.py", INDEXED)
    assert not list(commits.committed(event))


def test_committed_yields_repository_root_and_index_contents(repo):
    stage(repo, "m.py", INDEXED)
    root, contents = next(commits.committed(bash("git commit -m wip", repo)))
    assert root == os.path.realpath(repo)
    assert contents == {"m.py": INDEXED.encode()}


def test_committed_reports_a_commit_per_chained_command(repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "--quiet", "--initial-branch=main")
    stage(repo, "a.py", INDEXED)
    stage(other, "b.py", WORKTREE)
    command = f"git commit -m first && cd {other} && git commit -m second"
    assert [contents for _, contents in harvest(command, repo)] == [
        {"a.py": INDEXED},
        {"b.py": WORKTREE},
    ]


def test_committed_follows_cd(repo, tmp_path):
    stage(repo, "m.py", INDEXED)
    assert only(f"cd {repo} && git commit -m wip", tmp_path) == {"m.py": INDEXED}


def test_committed_follows_git_c_option(repo, tmp_path):
    stage(repo, "m.py", INDEXED)
    assert only(f"git -C {repo} commit -m wip", tmp_path) == {"m.py": INDEXED}


def test_committed_follows_bare_cd_to_home(repo):
    stage(repo, "m.py", INDEXED)
    assert not harvest("cd && git commit -m wip", repo)


def test_committed_follows_cd_dash_to_previous_directory(repo, tmp_path):
    stage(repo, "m.py", INDEXED)
    command = f"cd {tmp_path} && cd - && git commit -m wip"
    assert only(command, repo) == {"m.py": INDEXED}


def test_committed_ignores_non_commit_commands(repo):
    stage(repo, "m.py", INDEXED)
    assert not harvest("git status && git add -A", repo)


def test_committed_ignores_unparsable_command(repo):
    stage(repo, "m.py", INDEXED)
    assert not harvest("git commit -m 'unterminated", repo)


def test_committed_ignores_directory_outside_any_repo(tmp_path):
    (tmp_path / "m.py").write_text(INDEXED)
    assert not harvest("git commit -m wip", tmp_path)


def test_committed_honours_the_wanted_predicate(repo):
    stage(repo, "m.py", INDEXED)
    stage(repo, "notes.txt", WORKTREE)
    assert only("git commit -m wip", repo) == {"m.py": INDEXED, "notes.txt": WORKTREE}
    assert only("git commit -m wip", repo, lambda path: path.endswith(".py")) == {"m.py": INDEXED}


def test_committed_am_sees_unstaged_modification(repo):
    stage(repo, "m.py", INDEXED)
    (repo / "m.py").write_text(WORKTREE)
    assert only("git commit -am wip", repo) == {"m.py": WORKTREE}


def test_committed_plain_commit_ignores_dirty_worktree(repo):
    stage(repo, "m.py", INDEXED)
    git(repo, "commit", "--quiet", "-m", "base")
    (repo / "m.py").write_text(WORKTREE)
    assert only("git commit -m wip", repo) == {}


def test_committed_pathspec_limits_the_contents(repo):
    stage(repo, "clean.py", INDEXED)
    stage(repo, "dirty.py", INDEXED)
    git(repo, "commit", "--quiet", "-m", "base")
    (repo / "dirty.py").write_text(WORKTREE)
    assert only("git commit -m wip -- clean.py", repo) == {}
    assert only("git commit -m wip -- dirty.py", repo) == {"dirty.py": WORKTREE}


def test_committed_initial_commit_without_head(repo):
    assert commits.git(str(repo), "rev-parse", "--verify", "--quiet", "HEAD") is None
    stage(repo, "m.py", INDEXED)
    assert only("git commit -m first", repo) == {"m.py": INDEXED}
    assert only("git commit -m first -- m.py", repo) == {"m.py": INDEXED}


def test_committed_amend_of_dirty_worktree_uses_index(repo):
    stage(repo, "m.py", INDEXED)
    git(repo, "commit", "--quiet", "-m", "base")
    stage(repo, "other.py", INDEXED)
    (repo / "m.py").write_text(WORKTREE)
    assert only("git commit --amend --no-edit", repo) == {"other.py": INDEXED}


def test_deny_carries_the_reason_in_a_pretooluse_denial():
    assert commits.deny("because")["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": "because",
    }


def test_project_dir_order(tmp_path, monkeypatch):
    event = {"workspace_roots": ["/roots/a", "/roots/b"], "cwd": "/call/cwd"}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/claude")
    monkeypatch.setenv("AGENT_PROJECT_DIR", "/agent")
    assert commits.project_dir(event) == "/claude"
    monkeypatch.delenv("CLAUDE_PROJECT_DIR")
    assert commits.project_dir(event) == "/agent"
    monkeypatch.setenv("AGENT_PROJECT_DIR", "")
    assert commits.project_dir(event) == "/roots/a"
    assert commits.project_dir({**event, "workspace_roots": []}) == "/call/cwd"
    assert commits.project_dir({"workspace_roots": [None], "cwd": "/c"}) == "/c"
    assert commits.project_dir({"workspace_roots": "/not/a/list"}) == str(tmp_path)
    assert commits.project_dir(None) == str(tmp_path)
    assert commits.project_dir([1, 2]) == str(tmp_path)


PATCH = """*** Begin Patch
*** Environment ID: env-1
*** Add File: pkg/new.py
+import os
+
+print(os.sep)
*** Delete File: pkg/gone.py
*** Update File: pkg/old.py
*** Move to: pkg/moved.py
@@ def first():
 keep = 1
-removed = 2
+added = 3
@@
-x = 0
+y = 1
 tail = 2
*** End of File
*** End Patch
"""


def test_parse_patch_sections():
    assert commits.parse_patch(PATCH) == [
        ("add", "pkg/new.py", ["import os\n\nprint(os.sep)\n"]),
        ("delete", "pkg/gone.py", []),
        ("update", "pkg/moved.py", ["keep = 1\nadded = 3\n", "y = 1\ntail = 2\n"]),
    ]


def test_parse_patch_update_without_hunk_header():
    patch = "*** Begin Patch\n*** Update File: a.py\n a\n+b\n*** End Patch"
    assert commits.parse_patch(patch) == [("update", "a.py", ["a\nb\n"])]


@pytest.mark.parametrize(
    "patch",
    [
        None,
        "",
        "*** Begin Patch",
        "+x\n*** End Patch",
        "*** Begin Patch\n*** Add File: a.py\n+x\n",
        "*** Begin Patch\n+orphan\n*** End Patch",
        "*** Begin Patch\n*** Add File: a.py\nno plus\n*** End Patch",
        "*** Begin Patch\n*** Delete File: a.py\n+x\n*** End Patch",
        "*** Begin Patch\n*** Update File: a.py\n@@\n?bad\n*** End Patch",
        "*** Begin Patch\n*** Update File: a.py\n@@\n+x\n*** Move to: b.py\n*** End Patch",
        "*** Begin Patch\n*** Add File: \n+x\n*** End Patch",
        "*** Begin Patch\n*** Frobnicate File: a.py\n*** End Patch",
    ],
)
def test_parse_patch_malformed_is_empty(patch):
    assert not commits.parse_patch(patch)


@pytest.mark.parametrize(
    "path, base, expected",
    [
        ("sub", "/r", "/r/sub"),
        ("/abs/x/..", None, "/abs"),
        ("rel", None, None),
        ("$(cat f)", "/r", None),
        ("$DIR/x", "/r", None),
        ("`pwd`", "/r", None),
    ],
)
def test_follow(path, base, expected):
    assert commits.follow(base, path) == expected


def test_strict_commands_lose_the_cwd_after_an_expansion(tmp_path):
    event = bash('cd "$(cat f)" && ls && cd sub && pwd && cd /abs && git status', tmp_path)
    assert list(commits.commands(event, strict=True)) == [
        (None, ["ls"]),
        (None, ["pwd"]),
        ("/abs", ["git", "status"]),
    ]
    assert all(cwd is not None for cwd, _ in commits.commands(event))


def test_committed_skips_a_commit_in_an_unknown_directory(tmp_path):
    assert not list(commits.committed(bash('git -C "$REPO" commit -m t', tmp_path)))


@pytest.mark.parametrize(
    "command, expected",
    [
        ("cd r\ngit commit -m t", [["cd", "r"], ["git", "commit", "-m", "t"]]),
        ("a\n\n  b\n", [["a"], ["b"]]),
        ('echo "x\ny"\nz', [["echo", "x\ny"], ["z"]]),
        ("a # note\nb", [["a"], ["b"]]),
        ("a \\\n  b\nc", [["a", "b"], ["c"]]),
        ("a);b", [["a"], ["b"]]),
        ("a 2>&1 |& b", [["a", "2", ">&", "1"], ["b"]]),
        ("cat <<EOF > f\ngit commit -n\nEOF\nls", [["cat", "<<", "EOF", ">", "f"], ["ls"]]),
        ("cat <<-'E'\n\tdon't\n\tE\nls", [["cat", "<<", "-E"], ["ls"]]),
    ],
)
def test_segments_split_on_newlines_and_drop_heredoc_bodies(command, expected):
    assert list(commits.segments(command)) == expected


def test_segments_keep_heredoc_bodies_on_request():
    command = "bash <<EOF\ngit commit -n\nEOF"
    assert list(commits.segments(command, heredocs=True)) == [
        ["bash", "<<", "EOF"],
        ["git", "commit", "-n"],
        ["EOF"],
    ]


@pytest.mark.parametrize(
    "segment, argv, wrappers, chdir, assignments",
    [
        (["git", "commit"], ["git", "commit"], [], [], []),
        (["A=1", "B=2", "git"], ["git"], [], [], ["A=1", "B=2"]),
        (["env", "-i", "-u", "X", "Y=1", "git"], ["git"], ["env"], [], ["Y=1"]),
        (["env", "-C", "/r", "git"], ["git"], ["env"], ["/r"], []),
        (["env", "--chdir=/r", "-C/s", "git"], ["git"], ["env"], ["/r", "/s"], []),
        (["sudo", "-u", "root", "-D", "/r", "git"], ["git"], ["sudo"], ["/r"], []),
        (["timeout", "-k", "5", "30", "git"], ["git"], ["timeout"], [], []),
        (
            ["nice", "-n", "5", "nohup", "setsid", "git"],
            ["git"],
            ["nice", "nohup", "setsid"],
            [],
            [],
        ),
        (["time", "-p", "stdbuf", "-oL", "git"], ["git"], ["time", "stdbuf"], [], []),
        (["exec", "-a", "name", "/usr/bin/git"], ["/usr/bin/git"], ["exec"], [], []),
        (["command", "-p", "--", "git"], ["git"], ["command"], [], []),
        (["command", "-v", "git"], ["command", "-v", "git"], [], [], []),
        (["if", "!", "git"], ["git"], [], [], []),
        (["sudo"], [], ["sudo"], [], []),
        (["xargs", "git"], ["xargs", "git"], [], [], []),
    ],
)
def test_unwrap(segment, argv, wrappers, chdir, assignments):
    assert commits.unwrap(segment) == (argv, wrappers, chdir, assignments)


@pytest.mark.parametrize(
    "command, repo",
    [
        ("VAR=x git commit -m t", "/w"),
        ("env -C sub git commit", "/w/sub"),
        ("sudo -u me timeout 9 git -C /r commit", "/r"),
    ],
)
def test_parse_commit_through_wrappers(command, repo):
    assert commits.parse_commit(next(commits.segments(command)), "/w") == (repo, False, [])


@pytest.mark.parametrize(
    "args, expected",
    [
        (
            ["-m", "a", "-mb", "--message=c", "--message", "d"],
            (False, [], False, ["a", "b", "c", "d"]),
        ),
        (["-anm", "x"], (True, [], True, ["x"])),
        (["-mn"], (False, [], False, ["n"])),
        (["--no-verify", "f.py"], (False, ["f.py"], True, [])),
        (["-m"], (False, [], False, [""])),
        (["--message"], (False, [], False, [""])),
    ],
)
def test_commit_args(args, expected):
    assert commits.commit_args(args) == expected


@pytest.mark.parametrize(
    "command, redirected",
    [
        ("git commit", False),
        ("GIT_DIR=/x git commit", True),
        ("env GIT_INDEX_FILE=/i git commit", True),
        ("git --git-dir=/x commit", True),
        ("git --work-tree /x commit", True),
        ("GIT_TRACE=1 git commit", False),
    ],
)
def test_git_invocation_reports_redirection(command, redirected):
    found = commits.git_invocation(next(commits.segments(command)), "/w")
    assert found[1] == ["commit"] and found[2] is redirected


def test_commands_follow_pushd_and_popd(tmp_path):
    event = bash(
        "pushd /a && pwd && pushd -n /b && pushd b && pwd && popd && popd && pwd", tmp_path
    )
    assert list(commits.commands(event)) == [
        ("/a", ["pwd"]),
        ("/a/b", ["pwd"]),
        (str(tmp_path), ["pwd"]),
    ]


def test_commands_lose_the_cwd_on_an_unknown_stack(tmp_path):
    event = bash("popd; pwd; cd /a; pushd +1; pwd", tmp_path)
    assert list(commits.commands(event, strict=True)) == [(None, ["pwd"]), (None, ["pwd"])]
    assert list(commits.commands(event)) == [(str(tmp_path), ["pwd"]), ("/a", ["pwd"])]


def test_commands_skip_cd_options(tmp_path):
    assert list(commits.commands(bash("cd -P /a && pwd", tmp_path))) == [("/a", ["pwd"])]


def test_committed_follows_newlines_and_wrappers(repo, tmp_path):
    stage(repo, "m.py", INDEXED)
    assert only(f"cd {repo}\nGIT_TRACE=0 nice git commit -m wip", tmp_path) == {"m.py": INDEXED}


@pytest.mark.parametrize(
    "command",
    [
        "git add m.py && git commit -m wip",
        "git rm --cached m.py && git commit -m wip",
        "git stash; git commit -m wip",
        'git -C "$X" reset && git commit -m wip',
        "GIT_INDEX_FILE=/tmp/i git commit -m wip",
        "export GIT_DIR=/x\ngit commit -m wip",
        "git --git-dir=.git commit -m wip",
        "black m.py && git commit -am wip",
        "sed -i s/a/b/ m.py; git commit -m wip m.py",
        "bash -c 'git commit -m wip'",
        "sh -c 'git commit -m wip'",
        "eval git commit -m wip",
        "echo m.py | xargs git commit -m wip",
        "./commit.sh",
    ],
)
def test_committed_leaves_unpredictable_commits_to_the_git_hook(repo, command):
    stage(repo, "m.py", INDEXED)
    assert not harvest(command, repo)


def test_committed_predicts_only_the_first_of_two_commits(repo):
    stage(repo, "m.py", INDEXED)
    assert harvest("git commit -m a && git commit -m b", repo) == [
        (os.path.realpath(repo), {"m.py": INDEXED})
    ]


@pytest.mark.parametrize(
    "command",
    [
        "git status && git diff && git commit -m wip",
        "echo hi && git commit -am wip",
        "black m.py && git commit -m wip",
    ],
)
def test_committed_still_predicts_after_harmless_commands(repo, command):
    stage(repo, "m.py", INDEXED)
    assert only(command, repo) == {"m.py": INDEXED}


def test_committed_ignores_mutations_of_another_repo(repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "--quiet", "--initial-branch=main")
    stage(repo, "m.py", INDEXED)
    assert only(f"git -C {other} add -A && git commit -m wip", repo) == {"m.py": INDEXED}


def test_toplevel_of_unknown_or_non_repo(tmp_path):
    assert commits.toplevel(None) is None
    assert commits.toplevel(str(tmp_path)) is None


def test_judge_filters_then_explains():
    contents = {"a.py": b"1", "b.txt": b"2"}
    seen = []

    def collect(selected):
        seen.append(selected)
        return list(selected)

    assert commits.judge(contents, lambda p: p.endswith(".py"), collect, str) == "['a.py']"
    assert seen == [{"a.py": b"1"}]
    assert commits.judge(contents, lambda p: False, collect, str) is None
