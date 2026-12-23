"""Check inventory against linked, foreign and stale checkout directories."""

import subprocess

import pytest

from sweep_orphans import discover


def git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


@pytest.fixture(name="project")
def project_fixture(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    root = tmp_path / ".claude/worktrees"
    root.mkdir(parents=True)
    return tmp_path, root


def test_report_only(project):
    repo, root = project
    folder = root / "leftover"
    folder.mkdir()
    artifact = folder / "build"
    artifact.write_text("unfinished")
    (root / "note").touch()
    (root / "alias").symlink_to(folder)
    (folder / "cycle").symlink_to(root)
    (row,) = discover(repo)
    assert row["action"] == "orphan"
    assert row["path"] == str(folder)
    assert artifact.read_text() == "unfinished"


def test_checkout_markers(project):
    repo, root = project
    nested = root / "feature/nested"
    nested.mkdir(parents=True)
    (nested / ".git").write_text("gitdir: elsewhere")
    (root / "primary/.git").mkdir(parents=True)
    (root / "broken").mkdir()
    (root / "broken/.git").symlink_to(repo / "absent")
    assert not list(discover(repo))


def test_registered_without_marker(project):
    repo, root = project
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "--allow-empty",
        "-m",
        "base",
    )
    linked = root / "feature/linked"
    git(repo, "worktree", "add", "-b", "linked", linked)
    (linked / ".git").unlink()
    assert not list(discover(repo))


def test_alias(project):
    repo, root = project
    other = repo / "other"
    root.rename(other)
    (other / "data").mkdir()
    root.symlink_to(other)
    assert not list(discover(repo))


def test_unverified(tmp_path):
    (tmp_path / ".claude/worktrees").mkdir(parents=True)
    with pytest.raises(RuntimeError):
        list(discover(tmp_path))


def test_unreadable(project, monkeypatch):
    repo, root = project
    blocked = root / "blocked"
    blocked.mkdir()

    def deny(path, *, onerror):
        assert path == blocked
        onerror(PermissionError("unreadable"))

    monkeypatch.setattr("sweep_orphans.os.walk", deny)
    with pytest.raises(PermissionError, match="unreadable"):
        list(discover(repo))


def test_wrong_primary(project):
    repo, _ = project
    child = repo / "subdir"
    (child / ".claude/worktrees").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="primary checkout"):
        list(discover(child))
