"""Check scheduled cleanup against real linked worktrees and failure races."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import sweep_artifacts
import worktree_sweep
import sweep_repo


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


@pytest.fixture(name="pair")
def pair_fixture(tmp_path):
    repo = tmp_path / "project"
    tree = tmp_path / "other/.claude/worktrees/task"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text("build/\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "initial")
    git(repo, "worktree", "add", "-qb", "task", str(tree))
    (tree / "source").write_text("published")
    git(tree, "add", "source")
    git(tree, "commit", "-qm", "task")
    git(repo, "merge", "--ff-only", "task")
    return repo, tree


def run(repo, *, apply=True, check=lambda *_: None, busy=lambda _: False):
    (result,) = sweep_repo.sweep(repo, repo.parent, apply, check, busy)
    return result


def test_remove_with_untracked_and_ignored_files(pair):
    repo, tree = pair
    (tree / "build").mkdir()
    (tree / "build/output").write_text("ignored")
    (tree / "output").write_text("untracked")
    verified = []
    result = run(repo, apply=False, check=lambda *args: verified.append(args))
    assert result["action"] == "eligible"
    assert verified == [("task", git(tree, "rev-parse", "HEAD"))]
    assert (tree / "output").exists()
    assert run(repo)["action"] == "removed"
    assert not tree.exists()
    assert git(repo, "branch", "--format=%(refname:short)") == "main"
    assert (repo / "source").read_text() == "published"


@pytest.mark.parametrize("stage", [False, True])
def test_tracked(pair, stage):
    repo, tree = pair
    (tree / "source").write_text("private")
    if stage:
        git(tree, "add", ".")
    assert run(repo)["reason"] == "tracked changes"
    assert (tree / "source").read_text() == "private"


def test_lock_and_operation(pair):
    repo, tree = pair
    git(repo, "worktree", "lock", str(tree))
    assert run(repo)["action"] == "kept"
    git(repo, "worktree", "unlock", str(tree))
    (Path(git(tree, "rev-parse", "--absolute-git-dir")) / "index.lock").touch()
    assert run(repo)["reason"] == "operation in progress"


def test_protections(pair):
    repo, tree = pair
    assert run(repo, check=lambda *_: "remote unavailable")["reason"] == "remote unavailable"
    assert run(repo, busy=lambda p: p == tree)["reason"] == "busy"
    git(tree, "switch", "--detach", "-q")
    assert run(repo)["reason"] == "detached"
    git(tree, "switch", "-qc", "fresh")
    assert run(repo)["reason"] == "no verified branch advancement"
    git(tree, "branch", "-m", "master")
    assert run(repo)["reason"] == "protected branch"
    assert tree.exists()


def test_root_and_nested(pair):
    repo, tree = pair
    with pytest.raises(ValueError):
        list(sweep_repo.sweep(repo, tree, True, None, None))
    external = repo.parent.parent / f"{repo.parent.name}-external"
    git(repo, "worktree", "move", str(tree), str(external))
    assert run(repo)["reason"] == "unsafe worktree path"
    git(repo, "worktree", "move", str(external), str(tree))
    (tree / "other").mkdir()
    git(tree / "other", "init", "-q")
    assert run(repo)["reason"] == "nested checkout"


def test_advance_during_review(pair):
    repo, tree = pair

    def check(*_):
        git(tree, "commit", "--allow-empty", "-qm", "new work")

    assert run(repo, check=check)["reason"] == "worktree changed"
    assert git(tree, "log", "-1", "--format=%s") == "new work"


def test_branch_compare_and_swap(pair, monkeypatch):
    repo, tree = pair
    initial = git(tree, "rev-parse", "HEAD~")
    original = sweep_repo.prune.git

    def move_before_delete(root, *args):
        if "update-ref" in args:
            git(root, "branch", "-f", "task", initial)
        return original(root, *args)

    monkeypatch.setattr(sweep_repo.prune, "git", move_before_delete)
    assert run(repo)["action"] == "error"
    assert git(repo, "rev-parse", "task") == initial


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_hidden_changes(pair, flag):
    repo, tree = pair
    git(tree, "update-index", flag, "source")
    (tree / "source").write_text("private")
    assert run(repo)["reason"] == "hidden index entries"
    assert (tree / "source").read_text() == "private"


def test_read_only_build_directory(pair, monkeypatch):
    repo, tree = pair
    build = tree / "build"
    build.mkdir()
    (build / "artifact").touch()
    monkeypatch.setattr(sweep_repo.os, "access", lambda path, mode: Path(path) != build)
    assert run(repo)["reason"] == "worktree directory not writable"
    assert str(tree) in git(repo, "worktree", "list", "--porcelain")


def inspect_artifacts(pair, apply=True, busy=False):
    repo, _ = pair
    row = run(repo, check=lambda *_: "unmerged")
    args = SimpleNamespace(root=repo.parent, inventory=True, expire_artifacts=True, apply=apply)
    sweep_artifacts.inspect_tree(repo, row, args, lambda _: busy, worktree_sweep.usage)
    return row["artifacts"]


def make_output(tree, name, marker, ignored=True):
    folder = tree / name
    folder.mkdir(parents=True)
    contents = {
        "pyvenv.cfg": "home = /usr/bin",
        "CACHEDIR.TAG": "Signature: 8a477f597d28d172789f06886806bc55",
    }
    (folder / marker).write_text(contents.get(marker, "v1\n"))
    if ignored:
        with (tree / ".gitignore").open("a") as rules:
            rules.write(f"/{name}/\n")
    return folder


def test_expire(pair):
    _, tree = pair
    for name, marker in sweep_artifacts.MARKERS.items():
        make_output(tree, name, marker)
    sibling = make_output(tree, "out/target-private", "notes")
    git(tree, "add", ".gitignore")
    git(tree, "commit", "-qm", "ignore generated outputs")
    source = tree / "notes.py"
    source.write_text("draft")
    before = inspect_artifacts(pair, apply=False)
    assert len(before) == len(sweep_artifacts.MARKERS)
    assert all(x["action"] == "eligible" and x["allocated"] for x in before.values())
    assert all(x["action"] == "kept" for x in inspect_artifacts(pair, busy=True).values())
    removed = inspect_artifacts(pair)
    assert all(
        removed[name]["action"] == "removed" and not (tree / name).exists() for name in before
    )
    assert source.read_text() == "draft"
    assert (sibling / "notes").is_file()


def test_keep_artifacts(pair):
    _, tree = pair
    make_output(tree, ".venv", "pyvenv.cfg", ignored=False)
    make_output(tree, "target", "source")
    make_output(tree, ".agent-tmp", ".agent-guards-owned").joinpath(
        ".agent-guards-owned"
    ).write_text("private")
    tracked = make_output(tree, "out/target", "CACHEDIR.TAG") / "source"
    tracked.write_text("tracked")
    git(tree, "add", "-f", ".gitignore", str(tracked))
    git(tree, "commit", "-qm", "add source")
    (tree / "out/venv").symlink_to(tree / ".venv")
    items = inspect_artifacts(pair)
    assert len(items) == 4
    assert all(x["action"] == "kept" for x in items.values())
    assert tracked.read_text() == "tracked"
