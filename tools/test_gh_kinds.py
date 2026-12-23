"""Tests for the GitHub kinds of agent-wait against a scripted fake gh: every outcome,
conditional requests, stall detection and the heartbeat."""

import base64
import datetime
import json
import subprocess

import pytest

import agent_wait
import gh_kinds
import pr_wait
import watch_core as core

REPO = "acme/widget"
URL = f"https://github.com/{REPO}/pull/7"
SHA = "c" * 40
NEW = "d" * 40
PULL = f"repos/{REPO}/pulls/7"
RUNS = f"repos/{REPO}/commits/{SHA}/check-runs?per_page=100"
STATUS = f"repos/{REPO}/commits/{SHA}/status"
COMPARE = f"repos/{REPO}/compare/main...{SHA}?per_page=1"
JOB_URL = f"https://github.com/{REPO}/actions/runs/55/job/66"
WORKFLOW = """
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps: [{run: "true"}]
  e2e:
    name: end to end
    timeout-minutes: ${{ inputs.minutes }}
  lint:
    name: lint
    timeout-minutes: 5
"""


def ok(value, etag=None):
    reply = {"json": value}
    if etag:
        reply["etag"] = etag
    return reply


def pull(**overrides):
    data = {
        "number": 7,
        "html_url": URL,
        "state": "open",
        "merged": False,
        "mergeable": True,
        "mergeable_state": "clean",
        "draft": False,
        "head": {"sha": SHA, "ref": "feat"},
        "base": {"ref": "main", "repo": {"full_name": REPO}},
    }
    data.update(overrides)
    return data


def iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def check(name="test", status="completed", conclusion="success", started=None, url=JOB_URL):
    return {
        "id": hash(name) % 1000,
        "name": name,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "started_at": started,
        "details_url": url,
    }


def checks(*runs):
    return ok({"check_runs": list(runs) or [check()]})


def statuses(*items):
    return ok({"statuses": list(items)})


def compared(behind=0, etag=None):
    return ok({"behind_by": behind, "ahead_by": 1}, etag)


EVEN = (COMPARE, [compared()])


def script_pr(gh, pulls, runs=None, status=None, extra=()):
    gh.script(
        (PULL, pulls),
        (RUNS, runs or [checks()]),
        (STATUS, status or [statuses()]),
        *extra,
        EVEN,
    )


def last(capsys):
    captured = capsys.readouterr()
    return captured.out.strip().splitlines()[-1], captured.err


def wait(*argv):
    return agent_wait.main([*argv, "-R", REPO, "--interval", "0"])


def test_ready_without_merge(gh, capsys):
    script_pr(gh, [ok(pull())])
    assert wait("pr", "7") == core.OK
    line, err = last(capsys)
    assert line == f"agent-wait: READY: {URL}: ready to merge"
    assert "pr#7 1/1 passed; merge state clean" in err


@pytest.mark.parametrize(
    "overrides,code,outcome",
    [
        ({"merged": True, "state": "closed"}, core.OK, "MERGED"),
        ({"state": "closed"}, core.CLOSED, "CLOSED"),
        ({"mergeable": False}, core.CONFLICT, "CONFLICT"),
        ({"mergeable_state": "dirty"}, core.CONFLICT, "CONFLICT"),
        ({"mergeable_state": "behind"}, core.BEHIND, "BEHIND"),
        ({"mergeable_state": "blocked"}, core.BLOCKED, "BLOCKED"),
        ({"mergeable_state": "draft", "draft": True}, core.BLOCKED, "BLOCKED"),
    ],
)
def test_pr_final_states(gh, capsys, overrides, code, outcome):
    script_pr(gh, [ok(pull(**overrides))])
    assert wait("pr", "7") == code
    assert last(capsys)[0].startswith(f"agent-wait: {outcome}: {URL}")


def test_conflict_ends_the_wait_while_checks_run(gh, capsys):
    script_pr(gh, [ok(pull(mergeable=False))], [checks(check(status="in_progress"))])
    assert wait("pr", "7") == core.CONFLICT
    assert "rebase onto the base branch" in last(capsys)[0]


def test_behind_ends_the_wait_while_checks_run(gh, capsys):
    script_pr(
        gh, [ok(pull())], [checks(check(status="in_progress"))], extra=[(COMPARE, [compared(2)])]
    )
    assert wait("pr", "7") == core.BEHIND
    line = last(capsys)[0]
    assert line.startswith(f"agent-wait: BEHIND: {URL}: main has 2 commit(s) this branch lacks")
    assert "rebase onto origin/main" in line


def test_base_moving_mid_wait_ends_it_and_revalidates_the_compare(gh, capsys):
    script_pr(
        gh,
        [ok(pull(), "p")],
        [checks(check(status="in_progress"))],
        extra=[(COMPARE, [compared(0, "e0"), compared(0, "e0"), compared(1, "e1")])],
    )
    assert wait("pr", "7", "--merge") == core.BEHIND
    calls = gh.api_calls(COMPARE)
    assert len(calls) == 3 and "If-None-Match: e0" in calls[2]
    assert not [c for c in gh.calls() if c[:2] == ["pr", "merge"]]
    assert "main has 1 commit(s)" in last(capsys)[0]


def test_closed_pr_skips_the_compare(gh):
    script_pr(gh, [ok(pull(merged=True, state="closed"))])
    assert wait("pr", "7") == core.OK
    assert not gh.api_calls(COMPARE)


def test_failed_checks_and_statuses_are_named(gh, capsys):
    runs = checks(
        check(),
        check("lint", conclusion="failure"),
        check("build", conclusion="timed_out"),
    )
    script_pr(gh, [ok(pull())], [runs], [statuses({"context": "ci/legacy", "state": "error"})])
    assert wait("pr", "7") == core.FAILED
    line = last(capsys)[0]
    assert "CHECKS_FAILED" in line and "build, ci/legacy, lint" in line


def test_pending_then_ready_revalidates_with_etags(gh, clock, capsys):
    script_pr(
        gh,
        [ok(pull(), "p1")],
        [
            ok({"check_runs": [check(status="in_progress", started=iso(clock.wall))]}, "c1"),
            ok({"check_runs": [check(status="in_progress", started=iso(clock.wall))]}, "c1"),
            ok({"check_runs": [check()]}, "c2"),
        ],
        [statuses({"context": "ci/x", "state": "pending"}), statuses()],
    )
    assert agent_wait.main(["pr", "7", "-R", REPO]) == core.OK
    calls = gh.api_calls(PULL)
    assert len(calls) == 3
    assert "If-None-Match: p1" not in calls[0] and "If-None-Match: p1" in calls[1]
    assert "If-None-Match: c1" in gh.api_calls(RUNS)[1]
    assert clock.naps == [30, 30]
    err = last(capsys)[1]
    assert "waiting on test (in_progress 0s, job limit 360m); 0/2 passed" in err


def test_pr_merge_matches_the_head_and_reports(gh, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    script_pr(
        gh,
        [ok(pull()), ok(pull(merged=True, state="closed"))],
        extra=[(["pr", "merge"], [{"rc": 0}])],
    )
    assert wait("pr", "7", "--merge") == core.OK
    out = capsys.readouterr().out
    assert f"agent-wait: MERGED: {URL}" in out
    assert "is not a checkout of acme/widget: nothing cleaned" in out
    merge = [c for c in gh.calls() if c[:2] == ["pr", "merge"]][0]
    assert merge[2] == URL and "--squash" in merge and "--delete-branch" in merge
    assert merge[merge.index("--match-head-commit") + 1] == SHA


def test_pr_merge_failure(gh, capsys):
    script_pr(gh, [ok(pull())], extra=[(["pr", "merge"], [{"rc": 1, "stderr": "denied"}])])
    assert wait("pr", "7", "--merge", "--method", "rebase") == core.ERROR
    captured = capsys.readouterr()
    assert "MERGE_FAILED" in captured.out and "denied" in captured.err
    assert "--rebase" in [c for c in gh.calls() if c[:2] == ["pr", "merge"]][0]


def test_new_head_after_a_merge_attempt_waits_again(gh, capsys):
    moved = pull(head={"sha": NEW, "ref": "feat"})
    gh.script(
        (PULL, [ok(pull()), ok(moved), ok(moved), ok(pull(merged=True, state="closed"))]),
        (RUNS, [checks()]),
        (f"repos/{REPO}/commits/{NEW}/check-runs?per_page=100", [checks()]),
        (STATUS, [statuses()]),
        (f"repos/{REPO}/commits/{NEW}/status", [statuses()]),
        EVEN,
        (f"repos/{REPO}/compare/main...{NEW}?per_page=1", [compared()]),
        (["pr", "merge"], [{"rc": 1, "stderr": "head moved"}, {"rc": 0}]),
    )
    assert wait("pr", "7", "--merge") == core.OK
    merges = [c for c in gh.calls() if c[:2] == ["pr", "merge"]]
    assert [m[m.index("--match-head-commit") + 1] for m in merges] == [SHA, NEW]
    assert f"head moved {SHA[:12]} -> {NEW[:12]}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "next_runs, expected",
    [
        (checks(check(conclusion="failure")), core.FAILED),
        (ok({"check_runs": []}), core.BLOCKED),
    ],
)
def test_changed_head_gets_its_own_check_window(gh, clock, next_runs, expected):
    moved = pull(head={"sha": NEW, "ref": "feat"})
    new_runs = RUNS.replace(SHA, NEW)
    script_pr(
        gh,
        [ok(pull()), ok(moved)],
        [checks(check(status="in_progress"))],
        extra=[
            (new_runs, [ok({"check_runs": []}), next_runs]),
            (STATUS.replace(SHA, NEW), [statuses()]),
            (COMPARE.replace(SHA, NEW), [compared()]),
        ],
    )
    argv = ["pr", "7", "-R", REPO, "--merge", "--interval", "30", "--settle", "30"]
    assert agent_wait.main(argv) == expected
    assert sum(clock.naps) == 60
    assert len(gh.api_calls(new_runs)) == 2
    assert not any(call[:2] == ["pr", "merge"] for call in gh.calls())


def test_no_checks_settles_then_reports(gh, clock, capsys):
    script_pr(gh, [ok(pull())], [ok({"check_runs": []})])
    assert agent_wait.main(["pr", "7", "-R", REPO, "--settle", "60"]) == core.OK
    assert sum(clock.naps) >= 60
    assert "pr#7 no checks yet" in capsys.readouterr().err


def test_pr_timeout(gh, clock, capsys):
    del clock
    script_pr(gh, [ok(pull())], [checks(check(status="queued"))])
    argv = ["pr", "7", "-R", REPO, "--timeout", "90", "--queue-limit", "999"]
    assert agent_wait.main(argv) == core.TIMEOUT
    assert "gave up after 1m; last waiting on test (queued" in last(capsys)[0]


def test_queued_check_stalls(gh, clock, capsys):
    del clock
    script_pr(gh, [ok(pull())], [checks(check("e2e", status="queued"), check())])
    argv = ["pr", "7", "-R", REPO, "--queue-limit", "60"]
    assert agent_wait.main(argv) == core.STALLED
    line = last(capsys)[0]
    assert line.startswith(f"agent-wait: STALLED: {URL}: e2e queued 1m")
    assert "with no runner (queue limit 1m)" in line and JOB_URL in line


def workflow_api(gh_rules, minutes_text=WORKFLOW):
    content = base64.b64encode(minutes_text.encode()).decode()
    return [
        *gh_rules,
        (
            f"repos/{REPO}/actions/runs/55",
            [ok({"path": ".github/workflows/ci.yml", "head_sha": SHA})],
        ),
        (
            f"repos/{REPO}/contents/.github/workflows/ci.yml?ref={SHA}",
            [ok({"content": content})],
        ),
    ]


def test_in_progress_past_its_timeout_minutes_stalls(gh, clock, capsys):
    started = iso(clock.wall - 31 * 60)
    gh.script(
        *workflow_api(
            [
                (PULL, [ok(pull())]),
                (RUNS, [checks(check(status="in_progress", started=started), check("lint"))]),
                (STATUS, [statuses()]),
                EVEN,
            ]
        )
    )
    argv = ["pr", "7", "-R", REPO, "--heartbeat", "60", "--stall-grace", "120"]
    assert agent_wait.main(argv) == core.STALLED
    line, err = last(capsys)
    assert "waiting on test (in_progress 31m, job limit 30m); 1/2 passed" in err
    assert "test in progress 32m, past its timeout-minutes 30 and 2m grace" in line
    assert len(gh.api_calls(f"repos/{REPO}/actions/runs/55")) == 1


def test_heartbeat_names_the_slow_check_once_a_minute(gh, clock, capsys):
    started = iso(clock.wall - 11 * 60)
    gh.script(
        *workflow_api(
            [
                (PULL, [ok(pull(), "p")]),
                (
                    RUNS,
                    [
                        ok(
                            {
                                "check_runs": [
                                    check("end to end", status="in_progress", started=started),
                                    *(check(f"c{i}") for i in range(5)),
                                ]
                            },
                            "r",
                        )
                    ],
                ),
                (STATUS, [statuses()]),
                EVEN,
            ]
        )
    )
    argv = ["pr", "7", "-R", REPO, "--interval", "20", "--timeout", "200"]
    assert agent_wait.main(argv) == core.TIMEOUT
    lines = [l for l in last(capsys)[1].splitlines() if "pr#7" in l]
    assert len(lines) == 4
    assert lines[0].endswith(
        "pr#7 waiting on end to end (in_progress 11m, job limit 360m); 5/6 passed"
    )
    assert "+1m] pr#7 waiting on end to end (in_progress 12m" in lines[1]
    assert "+2m]" in lines[2] and "+3m]" in lines[3]


def test_pr_by_url_and_by_branch(gh, capsys):
    script_pr(gh, [ok(pull())])
    assert agent_wait.main(["pr", URL, "--interval", "0"]) == core.OK
    assert not [c for c in gh.calls() if c[:2] == ["api", "repos/{owner}/{repo}"]]
    gh.script(
        (
            ["api", "-i", "-H", "Accept: application/vnd.github+json", "repos/{owner}/{repo}"],
            [{"stdout": "HTTP/2.0 200 OK\n\n" + json.dumps({"full_name": REPO})}],
        ),
        (["pr", "view", "feat"], [ok({"number": 7})]),
        (PULL, [ok(pull())]),
        (RUNS, [checks()]),
        (STATUS, [statuses()]),
        EVEN,
    )
    assert agent_wait.main(["pr", "feat"]) == core.OK
    view = [c for c in gh.calls() if c[:2] == ["pr", "view"]][0]
    assert view[view.index("-R") + 1] == REPO
    gh.script((["pr", "view"], [{"rc": 1, "stderr": "no pull requests found"}]))
    assert wait("pr", "nope") == core.ERROR
    assert "no pull requests found" in capsys.readouterr().err


def test_pr_already_watched(gh, capsys):
    script_pr(gh, [ok(pull())])
    with subprocess.Popen(["sleep", "30"]) as holder:
        try:
            record = core.Record("pr", f"{REPO}#7", {"label": "pr#7"})
            record.data.update(pid=holder.pid, start=core.proc_stat(holder.pid)[2])
            record.claim()
            assert wait("pr", "7") == core.ALREADY_WATCHING
        finally:
            holder.kill()
    line = last(capsys)[0]
    assert f"another watcher (pid {holder.pid}, running" in line


def test_pr_wait_is_the_same_wait(gh, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    script_pr(gh, [ok(pull(mergeable=False))])
    assert pr_wait.main(["-R", REPO, "7"]) == core.CONFLICT
    assert last(capsys)[0].startswith(f"pr-wait: CONFLICT: {URL}")
    script_pr(gh, [ok(pull(merged=True))])
    assert pr_wait.main(["-R", REPO, "--merge", "7"]) == core.OK
    out = capsys.readouterr().out
    assert f"pr-wait: MERGED: {URL}" in out and "pr-wait: cleanup:" in out
    with pytest.raises(SystemExit):
        pr_wait.main(["--help"])
    assert "usage: pr-wait" in capsys.readouterr().out


def run_view(status, conclusion=None, **extra):
    return ok(
        {
            "id": 5,
            "status": status,
            "conclusion": conclusion,
            "html_url": f"https://github.com/{REPO}/actions/runs/5",
            "path": ".github/workflows/ci.yml",
            "head_sha": SHA,
            **extra,
        }
    )


def jobs(*items):
    return ok({"jobs": list(items)})


def job(name="build", status="completed", conclusion="success", **extra):
    return {
        "id": hash(name) % 1000,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "html_url": f"https://github.com/{REPO}/actions/runs/5/job/1",
        **extra,
    }


RUN = f"repos/{REPO}/actions/runs/5"
RUN_JOBS = f"{RUN}/jobs?per_page=100"


@pytest.mark.parametrize(
    "conclusion,code,outcome",
    [
        ("success", core.OK, "SUCCESS"),
        ("skipped", core.OK, "SUCCESS"),
        ("failure", core.FAILED, "FAILED"),
        ("cancelled", core.CLOSED, "CANCELLED"),
    ],
)
def test_run_by_id(gh, capsys, conclusion, code, outcome):
    gh.script(
        (RUN, [run_view("queued"), run_view("in_progress"), run_view("completed", conclusion)]),
        (
            RUN_JOBS,
            [
                jobs(job(status="queued", conclusion=None)),
                jobs(job(status="in_progress", conclusion=None, started_at=iso(core.wall()))),
                jobs(job(conclusion=conclusion), job("lint")),
            ],
        ),
    )
    assert wait("run", "5") == code
    line, err = last(capsys)
    assert line.startswith(f"agent-wait: {outcome}: https://github.com/{REPO}/actions/runs/5")
    assert "run 5 waiting on build (queued 0s); 0/1 jobs done" in err
    assert "completed; 2/2 jobs done" in err
    if code == core.FAILED:
        assert "failure: build;" in line


def test_run_of_a_branch_head_waits_for_it_to_appear(gh, capsys):
    listing = f"repos/{REPO}/actions/workflows/release.yml/runs?per_page=1&head_sha={SHA}"
    gh.script(
        (f"repos/{REPO}/commits/main", [ok({"sha": SHA})]),
        (listing, [ok({"workflow_runs": []}), ok({"workflow_runs": [{"id": 5}]})]),
        (RUN, [run_view("completed", "success")]),
        (RUN_JOBS, [jobs(job())]),
    )
    assert wait("run", "release.yml@main") == core.OK
    assert f"no release.yml run for {SHA[:12]} yet" in capsys.readouterr().err


def test_run_latest_and_sha(gh):
    gh.script(
        (
            f"repos/{REPO}/actions/workflows/ci.yml/runs?per_page=1&branch=dev",
            [ok({"workflow_runs": [{"id": 5}]})],
        ),
        (f"repos/{REPO}/actions/runs?per_page=1", [ok({"workflow_runs": [{"id": 5}]})]),
        (
            f"repos/{REPO}/actions/workflows/ci.yml/runs?per_page=1&head_sha={SHA}",
            [ok({"workflow_runs": [{"id": 5}]})],
        ),
        (RUN, [run_view("completed", "success")]),
        (RUN_JOBS, [jobs(job())]),
    )
    assert wait("run", "ci.yml@dev", "--latest") == core.OK
    assert wait("run", "--latest") == core.OK
    assert wait("run", f"ci.yml@{SHA}") == core.OK
    assert not [c for c in gh.calls() if "commits/" in c[-1]]


def test_run_errors_and_timeouts(gh, clock, capsys):
    del clock
    with pytest.raises(SystemExit):
        agent_wait.main(["run", "-R", REPO])
    assert wait("run", "no-ref") == core.ERROR
    assert "expected a run id, workflow@ref or --latest" in capsys.readouterr().err
    gh.script((f"repos/{REPO}/commits/nope", [{"status": 422, "stderr": "No commit found"}]))
    assert wait("run", "ci.yml@nope") == core.ERROR
    assert "No commit found" in capsys.readouterr().err
    gh.script(
        (
            f"repos/{REPO}/actions/workflows/ci.yml/runs?per_page=1&head_sha={SHA}",
            [ok({"workflow_runs": []})],
        )
    )
    assert agent_wait.main(["run", f"ci.yml@{SHA}", "-R", REPO, "--settle", "60"]) == core.TIMEOUT
    assert "no run appeared" in last(capsys)[0]


def test_run_queued_with_no_jobs_stalls(gh, clock, capsys):
    del clock
    gh.script((RUN, [run_view("queued")]), (RUN_JOBS, [jobs()]))
    assert agent_wait.main(["run", "5", "-R", REPO, "--queue-limit", "45"]) == core.STALLED
    assert "the run queued 1m with no runner" in last(capsys)[0]


def test_run_job_past_its_limit_stalls(gh, clock, capsys):
    gh.script(
        *workflow_api(
            [
                (RUN, [run_view("in_progress")]),
                (
                    RUN_JOBS,
                    [
                        jobs(
                            job(
                                "lint",
                                status="in_progress",
                                conclusion=None,
                                started_at=iso(clock.wall - 11 * 60),
                            )
                        )
                    ],
                ),
            ]
        )
    )
    assert agent_wait.main(["run", "5", "-R", REPO]) == core.STALLED
    assert "lint in progress 11m, past its timeout-minutes 5 and 5m grace" in last(capsys)[0]


ISSUE = f"repos/{REPO}/issues/5"


def issue(**overrides):
    data = {
        "number": 5,
        "state": "open",
        "comments": 0,
        "labels": [],
        "assignees": [],
        "html_url": f"https://github.com/{REPO}/issues/5",
    }
    data.update(overrides)
    return data


def comment(cid, user="bob"):
    return {"id": cid, "user": {"login": user}, "html_url": f"https://x/c{cid}"}


def comments_path(clock):
    stamp = iso(clock.wall - gh_kinds.SINCE_SLACK)
    return f"{ISSUE}/comments?per_page=100&since={stamp}"


def test_issue_closed(gh, capsys):
    gh.script((ISSUE, [ok(issue()), ok(issue(state="closed", state_reason="completed"))]))
    assert wait("issue", "5") == core.OK
    line = last(capsys)[0]
    assert "agent-wait: CLOSED:" in line and "completed" in line


def test_issue_comment_counts_only_new_ones_from_the_author(gh, clock, capsys):
    gh.script(
        (ISSUE, [ok(issue())]),
        (
            comments_path(clock),
            [
                ok([comment(1)]),
                ok([comment(1), comment(2, "mallory")]),
                ok([comment(1), comment(2, "mallory"), comment(3, "Bob")]),
            ],
        ),
    )
    argv = ["issue", "5", "-R", REPO, "--until", "comment", "--from", "bob"]
    assert agent_wait.main(argv) == core.OK
    line = last(capsys)[0]
    assert "COMMENTED" in line and "by Bob: https://x/c3" in line


@pytest.mark.parametrize(
    "until,later,outcome",
    [
        ("label:Ready", issue(labels=[{"name": "ready"}]), "LABELED"),
        ("assigned", issue(assignees=[{"login": "ann"}]), "ASSIGNED"),
    ],
)
def test_issue_label_and_assignee(gh, capsys, until, later, outcome):
    gh.script((ISSUE, [ok(issue()), ok(later)]))
    assert wait("issue", "5", "--until", until) == core.OK
    assert f"agent-wait: {outcome}:" in last(capsys)[0]


def test_issue_closed_first_is_moot(gh, capsys):
    gh.script((ISSUE, [ok(issue(state="closed"))]))
    assert wait("issue", "5", "--until", "label:x") == core.CLOSED
    assert "closed before label:x" in last(capsys)[0]
    assert wait("issue", "5", "--until", "soon") == core.ERROR


REVIEWS = f"{PULL}/reviews?per_page=100"


def review(rid, state, user="ann"):
    return {"id": rid, "state": state, "user": {"login": user}, "html_url": f"https://x/r{rid}"}


@pytest.mark.parametrize(
    "until,before,after,code,outcome",
    [
        ("approved", [], [review(1, "APPROVED")], core.OK, "APPROVED"),
        (
            "approved",
            [review(1, "CHANGES_REQUESTED")],
            [review(1, "CHANGES_REQUESTED"), review(2, "CHANGES_REQUESTED")],
            core.FAILED,
            "CHANGES_REQUESTED",
        ),
        ("changes", [], [review(1, "CHANGES_REQUESTED")], core.OK, "CHANGES_REQUESTED"),
        ("changes", [], [review(1, "APPROVED")], core.FAILED, "APPROVED"),
    ],
)
def test_review_decisions(gh, capsys, until, before, after, code, outcome):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    gh.script((PULL, [ok(pull())]), (REVIEWS, [ok(before), ok(after)]))
    assert wait("review", "7", "--until", until) == code
    assert last(capsys)[0].startswith(f"agent-wait: {outcome}: {URL}")


def test_review_already_approved_needs_no_wait(gh, capsys):
    gh.script(
        (PULL, [ok(pull())]),
        (
            REVIEWS,
            [
                ok(
                    [
                        review(1, "CHANGES_REQUESTED"),
                        review(2, "APPROVED"),
                        review(3, "DISMISSED", "zed"),
                        review(4, "APPROVED", "ann"),
                    ]
                )
            ],
        ),
    )
    assert wait("review", URL, "--until", "approved") == core.OK
    assert "approved; nothing to wait for" in last(capsys)[0]


def test_review_comment_from_any_channel(gh, clock, capsys):
    since = iso(clock.wall - gh_kinds.SINCE_SLACK)
    gh.script(
        (PULL, [ok(pull())]),
        (REVIEWS, [ok([])]),
        (f"repos/{REPO}/issues/7/comments?per_page=100&since={since}", [ok([])]),
        (f"{PULL}/comments?per_page=100&since={since}", [ok([]), ok([comment(9, "cat")])]),
    )
    assert agent_wait.main(["review", "7", "-R", REPO]) == core.OK
    line = last(capsys)[0]
    assert "REVIEWED" in line and "by cat" in line


@pytest.mark.parametrize("merged", [True, False])
def test_review_moot_when_the_pr_ends(gh, capsys, merged):
    gh.script((PULL, [ok(pull(state="closed", merged=merged))]), (REVIEWS, [ok([])]))
    assert wait("review", "7", "--until", "approved") == core.CLOSED
    assert ("MERGED" if merged else "CLOSED") in last(capsys)[0]


RELEASE = f"repos/{REPO}/releases/tags/v1.0"


def test_release_appears_publishes_and_uploads(gh, capsys):
    assets = [{"name": "tool-linux.tar.gz", "state": "uploaded"}, {"name": "sums", "state": "new"}]
    gh.script(
        (
            RELEASE,
            [
                {"status": 404, "json": {"message": "Not Found"}},
                ok({"draft": True}),
                ok({"draft": False, "assets": assets[:1] + [{"name": "sums", "state": "new"}]}),
                ok(
                    {
                        "draft": False,
                        "assets": assets[:1] + [{"name": "sums"}],
                        "html_url": "https://x/rel",
                    }
                ),
            ],
        )
    )
    assert wait("release", "v1.0", "--asset", "*linux*", "--asset", "sums") == core.OK
    line, err = last(capsys)
    assert line == "agent-wait: PUBLISHED: https://x/rel: published with 2 assets"
    for state in ("no release v1.0 yet", "draft", "assets 1/2, missing sums"):
        assert state in err


def test_api_transient_failures_are_retried(gh, clock, capsys):
    del clock
    gh.script(
        (
            RELEASE,
            [
                {"status": 502},
                {"status": 429},
                {"status": 0, "stderr": "dial"},
                {"status": 403, "headers": {"X-Ratelimit-Remaining": "0"}},
                ok({"draft": False}),
            ],
        )
    )
    assert agent_wait.main(["release", "v1.0", "-R", REPO]) == core.OK
    err = last(capsys)[1]
    assert "poll failed (1/10)" in err and "rate limited" in err


def test_api_hard_errors_and_too_many_transients(gh, clock, capsys):
    del clock
    gh.script((RELEASE, [{"status": 401, "stderr": "Bad credentials"}]))
    assert wait("release", "v1.0") == core.ERROR
    assert "Bad credentials" in capsys.readouterr().err
    gh.script((RELEASE, [{"status": 500}]))
    assert agent_wait.main(["release", "v1.0", "-R", REPO, "--timeout", "1e6"]) == core.ERROR
    assert "10 failed polls in a row" in last(capsys)[0]


def test_hung_gh_is_transient(monkeypatch):
    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(core.Transient, match="timed out"):
        gh_kinds.gh(["api", "x"])


def test_repo_defaults_to_the_checkout(gh):
    gh.script(
        ("repos/{owner}/{repo}", [ok({"full_name": REPO})]), (ISSUE, [ok(issue(state="closed"))])
    )
    assert agent_wait.main(["issue", "5", "--interval", "0"]) == core.OK


def test_parse_response_without_a_status_line():
    assert gh_kinds.parse_response("") == (None, {}, "")
    assert gh_kinds.parse_response("garbage") == (None, {}, "garbage")
    status, headers, body = gh_kinds.parse_response("HTTP/2.0 200 OK\r\nEtag: x\r\n\r\n{}")
    assert (status, headers, body) == (200, {"etag": "x"}, "{}")


def test_job_limits_and_names():
    limits = gh_kinds.job_limits(WORKFLOW)
    assert limits == {"test": 30, "e2e": None, "end to end": None, "lint": 5}
    assert not gh_kinds.job_limits("")

    class Api:
        """Answers a run and its workflow file."""

        def get(self, path, missing=False):
            del missing
            if "contents" in path:
                return {"content": base64.b64encode(WORKFLOW.encode()).decode()}
            return {"path": ".github/workflows/ci.yml", "head_sha": SHA}

    found = gh_kinds.Limits(Api(), REPO)
    assert found.minutes("test (3.12)", ".github/workflows/ci.yml", SHA) == 30
    assert found.minutes("caller / lint", ".github/workflows/ci.yml", SHA) == 5
    assert found.minutes("end to end", ".github/workflows/ci.yml", SHA) == 360
    assert found.minutes("x", "", "") == 360
    assert found.for_url("lint", JOB_URL) == 5
    assert found.for_url("lint", "https://ci.example/build/1") is None


def test_timestamps():
    assert gh_kinds.timestamp("1970-01-01T00:01:00Z") == 60
    assert gh_kinds.timestamp("") is None and gh_kinds.timestamp("soon") is None


def test_guard_update(gh):
    repo = "anarkiwi/chatgpt"
    pin = "FROM ghcr.io/anarkiwi/agent-guards:{} AS guards"
    file = {
        "filename": "Dockerfile.codex",
        "status": "modified",
        "patch": "-" + pin.format("0.9.0") + "\n+" + pin.format("0.14.0"),
    }
    data = pull(
        head={"sha": SHA, "repo": {"full_name": repo}},
        base={"ref": "main", "sha": NEW},
        user={"login": "dependabot[bot]"},
        changed_files=1,
        additions=1,
        deletions=1,
    )
    compare = f"repos/{repo}/compare/{NEW}...{SHA}"
    gh.script(
        (
            compare,
            [
                ok({"files": [f]})
                for f in [
                    file,
                    file,
                    dict(file, filename="other"),
                    dict(file, patch="extra"),
                    dict(file, patch=file["patch"].replace("0.9", "1.0")),
                ]
            ],
        ),
        (
            "repos/anarkiwi/agent-guards/releases/latest",
            [ok({"tag_name": "v0.14.0"}), ok({"tag_name": "v0.15.0"})],
        ),
    )
    api = gh_kinds.Api()
    assert not gh_kinds.guard_update(api, repo, data, NEW)
    assert not gh_kinds.guard_update(api, repo, dict(data, changed_files=2), SHA)
    assert not gh_kinds.guard_update(api, repo, dict(data, user={"login": "other"}), SHA)
    assert gh_kinds.guard_update(api, repo, data, SHA)
    for _ in range(4):
        assert not gh_kinds.guard_update(api, repo, data, SHA)


def test_unrelated_pr_never_auto_merged(gh):
    script_pr(gh, [ok(pull())])
    assert wait("pr", "7", "--merge", "--guard-update", SHA) == core.BLOCKED
    assert not any(call[:2] == ["pr", "merge"] for call in gh.calls())


def test_wait_turn_then_rebase(gh, clock, monkeypatch, capsys):
    owner = gh_kinds.merge_turn.Turn(REPO, 8)
    owner.update(pull(head={"ref": "owner", "sha": NEW}), True)
    script_pr(gh, [ok(pull())], extra=[(COMPARE, [compared(), compared(1)])])

    def release(seconds):
        clock.advance(seconds)
        owner.finish()

    monkeypatch.setattr(core, "sleep", release)
    assert wait("pr", "7", "--merge") == core.BEHIND
    assert "WAIT_TURN: main reserved by PR #8" in last(capsys)[1]
    assert not [c for c in gh.calls() if c[:2] == ["pr", "merge"]]
    assert gh_kinds.merge_turn.reservations(REPO)[0]["number"] == 7
    script_pr(
        gh, [ok(pull())], [checks(check(conclusion="failure"))], extra=[(COMPARE, [compared(1)])]
    )
    assert wait("pr", "7", "--merge") == core.FAILED
    assert not gh_kinds.merge_turn.reservations(REPO)


def test_base_moves_during_admission(gh):
    script_pr(gh, [ok(pull())], extra=[(COMPARE, [compared(), compared(1)])])
    assert wait("pr", "7", "--merge") == core.BEHIND
    assert not [c for c in gh.calls() if c[:2] == ["pr", "merge"]]
