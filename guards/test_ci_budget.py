import json
import subprocess

import pytest

import ci_budget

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
        "actions/runs?event=pull_request&status=completed&per_page=1": {
            "workflow_runs": [{"conclusion": "failure", "check_suite_id": 1, "html_url": "run-url"}]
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
    ci_budget.advise(REMOTE)
    output = capsys.readouterr().err
    assert ("run-url" in output) == warning
    assert ("offer to merge" in output) == warning


def test_unavailable(monkeypatch, capsys):
    def unavailable(*args, **kwargs):
        raise subprocess.TimeoutExpired("gh", 6)

    monkeypatch.setattr(ci_budget.subprocess, "check_output", unavailable)
    ci_budget.advise(REMOTE)
    ci_budget.advise("/local/path")
    assert not capsys.readouterr().err
