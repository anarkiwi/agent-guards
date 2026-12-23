import json
import os
import time
from pathlib import Path

import pytest

import worktree_sweep as cli


def test_links(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    source = root / "source"
    source.write_bytes(b"x" * 8192)
    (root / "inside").hardlink_to(source)
    outside = tmp_path / "outside"
    outside.hardlink_to(source)
    data = cli.usage(root, {source.stat().st_ino})
    assert data["allocated"] == (root.stat().st_blocks + source.stat().st_blocks) * 512
    assert data["exclusive"] == root.stat().st_blocks * 512
    assert data["active"]
    outside.unlink()
    assert cli.usage(root)["exclusive"] == data["allocated"]


def test_ancestry():
    first = {}
    assert cli.aged(lambda *_: "ancestor", {}, first, 24)("branch", "a")
    first["branch:a"] -= 90000
    verify = cli.aged(lambda *_: "ancestor", first, {}, 24)
    assert verify("branch", "a") is None
    assert verify("branch", "b")
    assert cli.aged(lambda *_: "open", first, {}, 24)("branch", "a") == "open"


@pytest.fixture(name="options")
def options_fixture(tmp_path, monkeypatch):
    uid = os.getuid()
    if uid == 0:
        pytest.skip("owner execution only")
    repo = tmp_path / "repo"
    (repo / ".git/worktrees").mkdir(parents=True)
    tree = tmp_path / "linked"
    tree.mkdir()
    (tree / ".git").touch()
    activity = tmp_path / "activity"
    activity.write_text(f"{tree}\ncomplete\n")
    monkeypatch.setattr(cli.sweep_github, "checker", lambda *_: lambda *_: None)
    return [
        "--root",
        str(tmp_path),
        "--state",
        str(tmp_path / "state"),
        "--activity",
        str(activity),
    ]


def test_sweep(options, monkeypatch, capsys):
    def sweep(repo, root, apply, check, busy):
        assert repo == root / "repo"
        assert check("branch", "head") is None
        assert busy(root / "linked")
        assert busy(repo)
        yield {"action": "kept", "reason": "busy", "path": str(root / "linked")}
        if apply:
            yield {"action": "kept", "reason": "verification failed", "path": str(repo)}

    monkeypatch.setattr(cli.sweep_repo, "sweep", sweep)
    assert cli.main([*options, "--dry-run", "--inventory"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["allocated"] > 0
    state = Path(options[3]) / "repo/ancestry.json"
    assert not state.exists()
    assert cli.main([*options, "--apply"]) == 1
    assert state.exists()


def test_blocked(options, monkeypatch):
    def fail(*_):
        raise RuntimeError("locked")

    monkeypatch.setattr(cli.sweep_repo, "sweep", fail)
    assert cli.main(options) == 1
    stale = time.time() - 7200
    os.utime(options[-1], (stale, stale))
    with pytest.raises(ValueError):
        cli.main(options)
    with pytest.raises(SystemExit):
        cli.main([*options, "--hours", "0"])


def test_orphan_only(options, monkeypatch, capsys):
    repo = Path(options[1]) / "repo"
    (repo / ".git/worktrees").rmdir()
    folder = repo / ".claude/worktrees/leftover"
    folder.mkdir(parents=True)
    monkeypatch.setattr(cli.sweep_orphans, "_registered", lambda *_: set())
    assert cli.main([*options, "--inventory", "--apply", "--expire-artifacts"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["action"] == "orphan" and row["allocated"] > 0 and folder.exists()
