"""Tests for ref_transaction.py, in-process over real repos and hand-made commits."""

import io
import subprocess
import sys

import pytest

import commits
import ref_transaction
from hooktest import git, own_hook, stage

BAD_PY = "def f( a ):\n  return  a\n"
GOOD_PY = "def f(a):\n    return a\n"
DATED = "# added 2024-05-01\nx = 1\n"
ZERO = "0" * 40
BLACK = "this commit would record unformatted files"
TXN = "reference-transaction"


def out(repo, *args, data=None):
    return subprocess.run(
        ("git", "-C", str(repo)) + args, input=data, capture_output=True, text=True, check=True
    ).stdout.strip()


def blob(repo, content):
    return out(repo, "hash-object", "-w", "--stdin", data=content)


def commit(repo, files, parents=(), message="change"):
    """Write a commit holding files ({path: text}) on top of the first parent's tree."""
    entries = {}
    if parents:
        for line in out(repo, "ls-tree", "-r", parents[0]).splitlines():
            meta, path = line.split("\t")
            entries[path] = meta
    for path, text in files.items():
        if text is None:
            entries.pop(path, None)
        else:
            entries[path] = f"100644 blob {blob(repo, text)}"
    listing = "".join(f"{meta}\t{path}\n" for path, meta in entries.items())
    tree = out(repo, "mktree", data=listing)
    args = [arg for parent in parents for arg in ("-p", parent)]
    return out(repo, "commit-tree", tree, *args, "-m", message)


@pytest.fixture(name="based")
def based_fixture(repo, monkeypatch):
    stage(repo, "good.py", GOOD_PY)
    git(repo, "commit", "-qm", "base")
    monkeypatch.chdir(repo)
    return repo


def update(old, new, ref="refs/heads/main"):
    return f"{old} {new} {ref}\n"


def run(state, text, capsys):
    status = ref_transaction.main([state], text.encode())
    return status, capsys.readouterr().err


def test_tips_keep_branches_and_head_only():
    text = (
        update(ZERO, "a" * 40)
        + update(ZERO, "a" * 40, "HEAD")
        + update("b" * 40, ZERO, "refs/heads/gone")
        + update(ZERO, "c" * 40, "refs/remotes/origin/main")
        + update(ZERO, "d" * 40, "refs/tags/v1")
        + update(ZERO, "e" * 40, "refs/stash")
        + update(ZERO, "f" * 40, "ORIG_HEAD")
        + "garbage\n"
        + update(ZERO, "ref:refs/heads/x", "HEAD")
        + update(ZERO, "1" * 64, "refs/heads/sha256")
    )
    assert ref_transaction.tips(text) == ["a" * 40, "1" * 64]


def test_formatted_commit_passes(based, capsys):
    new = commit(based, {"more.py": GOOD_PY}, [out(based, "rev-parse", "HEAD")])
    assert run("prepared", update(ZERO, new), capsys) == (0, "")


@pytest.mark.parametrize(
    "files, finding",
    [({"bad.py": BAD_PY}, BLACK), ({"dated.py": DATED}, "dated.py:1: a date")],
)
def test_failing_commit_refused(based, capsys, files, finding):
    new = commit(based, files, [out(based, "rev-parse", "HEAD")], "sneaky subject")
    status, err = run("prepared", update(ZERO, new, "HEAD"), capsys)
    assert status == 1
    assert finding in err
    assert f"commit {new[:12]} sneaky subject:" in err
    assert "--no-verify does not skip it" in err


def test_other_states_do_not_check(based, capsys):
    new = commit(based, {"bad.py": BAD_PY}, [out(based, "rev-parse", "HEAD")])
    assert run("committed", update(ZERO, new), capsys) == (0, "")
    assert run("aborted", update(ZERO, new), capsys) == (0, "")


def test_commits_already_reachable_are_not_checked(based, capsys):
    bad = commit(based, {"bad.py": BAD_PY}, [out(based, "rev-parse", "HEAD")])
    git(based, "update-ref", "refs/remotes/origin/main", bad)
    assert run("prepared", update(ZERO, bad, "refs/heads/feature"), capsys) == (0, "")


def test_stashed_commits_are_still_checked(based, capsys):
    bad = commit(based, {"bad.py": BAD_PY}, [out(based, "rev-parse", "HEAD")])
    git(based, "update-ref", "refs/stash", bad)
    assert run("prepared", update(ZERO, bad, "refs/heads/feature"), capsys)[0] == 1


def test_deletions_and_binary_files_pass(based, capsys):
    base = out(based, "rev-parse", "HEAD")
    new = commit(based, {"good.py": None, "data.py.bin": "\0\1\2"}, [base])
    assert run("prepared", update(base, new), capsys) == (0, "")


def test_root_commit_checks_its_whole_tree(based, capsys):
    root = commit(based, {"bad.py": BAD_PY})
    assert run("prepared", update(ZERO, root, "refs/heads/orphan"), capsys)[0] == 1


def test_merge_checks_only_what_differs_from_every_parent(based, capsys):
    base = out(based, "rev-parse", "HEAD")
    upstream = commit(based, {"bad.py": BAD_PY}, [base])
    git(based, "update-ref", "refs/remotes/origin/main", upstream)
    ours = commit(based, {"mine.py": GOOD_PY}, [base])
    git(based, "update-ref", "refs/heads/main", ours)
    clean = commit(based, {"bad.py": BAD_PY}, [ours, upstream])
    assert run("prepared", update(ours, clean), capsys) == (0, "")
    resolved = commit(based, {"bad.py": BAD_PY + "\n"}, [ours, upstream])
    status, err = run("prepared", update(ours, resolved), capsys)
    assert status == 1 and "bad.py" in err


def chain(repo, contents):
    parent = out(repo, "rev-parse", "HEAD")
    for text in contents:
        parent = commit(repo, {"x.py": text}, [parent])
    return parent


def test_each_commit_checked_with_progress(based, capsys):
    tip = chain(based, [GOOD_PY, BAD_PY, GOOD_PY])
    status, err = run("prepared", update(ZERO, tip), capsys)
    assert status == 1
    assert "checked commit 3/3" in err and err.count("commit ") >= 1


def test_past_the_cap_the_net_change_is_checked(based, capsys, monkeypatch):
    monkeypatch.setattr(ref_transaction, "MAX_COMMITS", 2)
    assert run("prepared", update(ZERO, chain(based, [GOOD_PY, BAD_PY, GOOD_PY])), capsys) == (
        0,
        "",
    )
    status, err = run("prepared", update(ZERO, chain(based, [GOOD_PY, GOOD_PY, BAD_PY])), capsys)
    assert status == 1
    assert "3 new commits: checked the net change of each tip." in err


def test_cap_with_no_boundary_checks_the_whole_tree(based, monkeypatch):
    monkeypatch.setattr(ref_transaction, "MAX_COMMITS", 0)
    root = commit(based, {"x.py": GOOD_PY})
    plan = ref_transaction.units([(root, [])])
    assert plan == [(root, [])]
    assert set(ref_transaction.changed(root, [])) == {"x.py"}


def test_git_failure_refuses(based, capsys, monkeypatch):
    new = commit(based, {"more.py": GOOD_PY}, [out(based, "rev-parse", "HEAD")])
    monkeypatch.setattr(commits, "GIT", "false")
    status, err = run("prepared", update(ZERO, new), capsys)
    assert status == 1
    assert "could not check the commits" in err
    assert ref_transaction.subject(new) == ""


def test_read_blobs_of_nothing():
    assert not ref_transaction.read_blobs([])


def test_own_hook_chained_with_arguments_and_stdin(based, tmp_path, capsys):
    log = tmp_path / "log"
    own_hook(based, f'echo "$1" >> {log}; cat >> {log}; exit 7', TXN)
    text = update(ZERO, out(based, "rev-parse", "HEAD"))
    assert run("committed", text, capsys)[0] == 7
    assert log.read_text() == "committed\n" + text


def test_own_hook_not_run_after_a_finding(based, tmp_path, capsys):
    log = tmp_path / "log"
    own_hook(based, f"touch {log}", TXN)
    new = commit(based, {"bad.py": BAD_PY}, [out(based, "rev-parse", "HEAD")])
    assert run("prepared", update(ZERO, new), capsys)[0] == 1
    assert not log.exists()


def test_reads_stdin_when_no_data_given(based, monkeypatch, capsys):
    new = commit(based, {"bad.py": BAD_PY}, [out(based, "rev-parse", "HEAD")])
    stdin = io.TextIOWrapper(io.BytesIO(update(ZERO, new).encode()))
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "argv", ["ref_transaction.py", "prepared"])
    assert ref_transaction.main() == 1
    assert BLACK in capsys.readouterr().err
