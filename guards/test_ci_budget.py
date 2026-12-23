from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import subprocess

import pytest

import ci_budget


@pytest.fixture(autouse=True)
def workspace(repo, monkeypatch):
    monkeypatch.chdir(repo)


REMOTE = "git@github.com:owner/project.git"


@pytest.mark.parametrize(
    "message,warning",
    [
        (
            "The job was not started because recent account payments have failed or "
            "your spending limit needs to be increased.",
            True,
        ),
        ("The job was not started because runners were unavailable", False),
        ("Test failed in billing module", False),
    ],
)
def test_annotation(monkeypatch, capsys, message, warning):
    responses = {
        "actions/runs?per_page=100": {
            "workflow_runs": [
                dict(
                    run(1, "completed"), conclusion="failure", check_suite_id=1, html_url="run-url"
                )
            ]
        },
        "check-suites/1/check-runs?status=completed": {
            "check_runs": [{"conclusion": "failure", "id": 2, "output": {"annotations_count": 1}}]
        },
        "check-runs/2/annotations": [{"message": message}],
    }

    def api(args, **kwargs):
        assert 0 < kwargs["timeout"] <= 6
        prefix = "repos/owner/project/"
        assert args[-1].startswith(prefix)
        return json.dumps(responses[args[-1].removeprefix(prefix)])

    monkeypatch.setattr(ci_budget.subprocess, "check_output", api)
    assert ci_budget.admit(REMOTE, {"main"})
    output = capsys.readouterr().err
    assert ("run-url" in output) == warning
    assert ("offer to merge" in output) == warning


def test_unavailable(monkeypatch, capsys):
    def unavailable(*args, **kwargs):
        raise subprocess.TimeoutExpired("gh", 6)

    monkeypatch.setattr(ci_budget.subprocess, "check_output", unavailable)
    assert ci_budget.admit(REMOTE, {"main"})
    assert "incomplete" in capsys.readouterr().err
    assert ci_budget.admit("/local/path", {"main"})
    assert not capsys.readouterr().err


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def run(number, status="queued"):
    return {
        "id": number,
        "run_attempt": 1,
        "workflow_id": 7,
        "status": status,
        "created_at": stamp(number),
        "event": "pull_request",
        "conclusion": None,
        "head_repository": {"full_name": "Owner/Project"},
        "head_branch": f"branch-{number}",
        "html_url": f"url-{number}",
    }


def job(created, status="queued"):
    return {
        "created_at": stamp(created),
        "labels": ["linux", "X64"],
        "status": status,
        "runner_id": 0 if status == "queued" else 1,
    }


def actions(monkeypatch, runs, jobs):
    calls = []

    def api(args, **_kwargs):
        path = args[-1]
        calls.append(path)
        if path.endswith("/actions/runs?per_page=100"):
            return json.dumps({"workflow_runs": runs})
        items = jobs[int(path.split("/")[-2])]
        return json.dumps({"jobs": items, "total_count": len(items)})

    monkeypatch.setattr(ci_budget.subprocess, "check_output", api)
    monkeypatch.setattr(ci_budget.time, "time", lambda: 5000)
    return calls


def test_backlog_and_recovery(monkeypatch, capsys):
    runs = [run(i) for i in range(40, 0, -1)]
    calls = actions(monkeypatch, runs, {1: [job(1)]})
    assert not ci_budget.admit(REMOTE, {"other"})
    warning = capsys.readouterr().err
    assert "suspected CI stall" in warning and "agent-ci" in warning
    assert "billing" not in warning
    assert len(calls) == 2
    runs.clear()
    assert not ci_budget.admit(REMOTE, {"other"})
    monkeypatch.setattr(ci_budget.time, "time", lambda: 5000 + ci_budget.CACHE_SECONDS)
    assert ci_budget.admit(REMOTE, {"other"})
    assert len(calls) == 3


@pytest.mark.parametrize("started", [False, True])
def test_congestion(monkeypatch, capsys, started):
    workers = [job(1, "in_progress")] if started else []
    actions(monkeypatch, [run(1, "in_progress")], {1: workers + [job(1 if started else 4999)]})
    assert ci_budget.admit(REMOTE, {"other"})
    assert "Batch changes" in capsys.readouterr().err
    assert not ci_budget.admit(REMOTE, {"other", "branch-1"})
    assert "url-1" in capsys.readouterr().err


@pytest.mark.parametrize(
    "labels,start,allowed",
    [
        (["x64", "Linux"], 2100, True),
        (["other"], 2100, False),
        (["linux", "x64"], 10, False),
        (["linux", "x64"], 4100, True),
    ],
)
def test_history(monkeypatch, labels, start, allowed):
    past = dict(job(1, "completed"), labels=labels, started_at=stamp(start))
    actions(
        monkeypatch,
        [run(3500), dict(run(1, "completed"), conclusion="success")],
        {3500: [job(3500)], 1: [past]},
    )
    assert ci_budget.admit(REMOTE, {"other"}) is allowed


def test_no_jobs(monkeypatch):
    actions(monkeypatch, [run(1)], {1: []})
    assert not ci_budget.admit(REMOTE, {"other"})


def test_concurrent_refresh(monkeypatch):
    fork = dict(run(1), head_repository={"full_name": "fork/project"})
    calls = actions(monkeypatch, [fork, run(2, "waiting")], {})
    with ThreadPoolExecutor(max_workers=6) as threads:
        assert all(threads.map(lambda _: ci_budget.admit(REMOTE, {"branch-1"}), range(12)))
    assert len(calls) == 1


def test_recent_start(monkeypatch):
    done = dict(job(5, "completed"), started_at=stamp(100))
    actions(monkeypatch, [run(1, "in_progress")], {1: [job(1), done]})
    assert ci_budget.admit(REMOTE, {"other"})


def test_request_limit(monkeypatch, capsys):
    runs = [run(i, "in_progress") for i in range(12)]
    calls = actions(monkeypatch, [run(50), *runs], {i: [] for i in range(12)})
    assert ci_budget.admit(REMOTE, {"other"})
    assert "incomplete" in capsys.readouterr().err
    assert not ci_budget.admit(REMOTE, {"branch-50"})
    assert len(calls) == 8
