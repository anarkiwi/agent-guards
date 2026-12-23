"""Integration queue arbitration and recovery."""

from concurrent.futures import ThreadPoolExecutor

import pytest

import merge_turn as queue

REPO = "Org/Repo"


@pytest.fixture(autouse=True)
def isolated_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MERGE_DIR", str(tmp_path))


def pull(number, base="main"):
    return {"base": {"ref": base}, "head": {"ref": f"topic/{number}", "sha": str(number)}}


def test_storage(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_MERGE_DIR")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert queue.directory() == tmp_path / "agent-merge"
    monkeypatch.setattr(queue.commits, "git", lambda *a, **kw: ".git\n")
    assert str(queue.directory()) == ".git/agent-guards/merge"


def test_parallel_registration():
    turns = [queue.Turn(REPO, n) for n in range(1, 10)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        owners = set(pool.map(lambda turn: turn.update(pull(turn.number), True), turns))
    (owner,) = queue.reservations(REPO.lower())
    assert owners == {owner["number"]}
    assert set(owner["waiting"].values()) == set(range(1, 10)) - owners
    assert not queue.reservations("other/repo")


def test_handoff_and_retarget():
    first, second, resumed = (queue.Turn(REPO, n) for n in [9, 1, 9])
    assert first.update(pull(9), False) is None
    assert first.update(pull(9), True) == 9
    assert second.update(pull(1), True) == 9
    with pytest.raises(ValueError, match="another merge waiter"):
        resumed.update(pull(9), True)
    first.finish(handoff=True)
    assert resumed.update(pull(99), False) == 9
    assert second.update(pull(1), True) == 9
    assert resumed.update(pull(99, "next"), True) == 9
    assert second.update(pull(1), True) == 1
    resumed.finish()
    second.finish()
    assert not queue.reservations(REPO)


def test_expiry_and_stale_release(monkeypatch):
    first, second, replacement = (queue.Turn(REPO, n) for n in [1, 2, 1])
    monkeypatch.setattr(queue.time, "time", lambda: 0)
    first.update(pull(1), True)
    monkeypatch.setattr(queue.time, "time", lambda: 1)
    second.update(pull(2), True)
    monkeypatch.setattr(queue.time, "time", lambda: queue.waiters.QUEUE_LIMIT)
    assert replacement.update(pull(1), True) == 2
    first.finish()
    assert queue.reservations(REPO)[0]["waiting"] == {"topic/1": 1}
