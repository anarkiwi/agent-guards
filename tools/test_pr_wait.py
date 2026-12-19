import fcntl
import json
import os
import subprocess

import pytest

import pr_wait

URL = "https://github.com/acme/widget/pull/7"
SHA = "a" * 40
NEW_SHA = "b" * 40
PASS = {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}
RUNNING = {"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS", "conclusion": ""}


def pr(**overrides):
    status = {
        "number": 7,
        "url": URL,
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": SHA,
        "statusCheckRollup": [PASS],
    }
    status.update(overrides)
    return status


class FakeGh:
    """Serves scripted `gh pr view` results in order, repeating the last; records every argv."""

    def __init__(self, views, merge_rc=0, merge_stderr=""):
        self.views = list(views)
        self.merge_rc = merge_rc
        self.merge_stderr = merge_stderr
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["pr", "merge"]:
            return subprocess.CompletedProcess(args, self.merge_rc, "", self.merge_stderr)
        result = self.views.pop(0) if len(self.views) > 1 else self.views[0]
        if isinstance(result, str):
            return subprocess.CompletedProcess(args, 1, "", result)
        return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

    def merges(self):
        return [call for call in self.calls if call[:2] == ["pr", "merge"]]


@pytest.fixture(name="clock")
def fixture_clock(monkeypatch, tmp_path):
    now = [1000.0]
    monkeypatch.setattr(pr_wait, "clock", lambda: now[0])
    monkeypatch.setattr(pr_wait, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    return now


def run(monkeypatch, views, argv=("7",), **kwargs):
    fake = FakeGh(views, **kwargs)
    monkeypatch.setattr(pr_wait, "gh", fake)
    return pr_wait.main(list(argv)), fake


def last_line(capsys):
    return capsys.readouterr().out.strip().splitlines()[-1]


def test_already_merged(monkeypatch, clock, capsys):
    del clock
    code, fake = run(monkeypatch, [pr(state="MERGED")])
    assert code == pr_wait.OK
    assert last_line(capsys).startswith(f"pr-wait: MERGED: {URL}")
    assert fake.calls[0] == ["pr", "view", "7", "--json", pr_wait.FIELDS]


def test_repo_passed_to_view(monkeypatch, clock):
    del clock
    _, fake = run(monkeypatch, [pr(state="MERGED")], argv=["-R", "acme/widget", "7"])
    assert fake.calls[0][:5] == ["pr", "view", "7", "-R", "acme/widget"]


def test_closed(monkeypatch, clock, capsys):
    del clock
    code, _ = run(monkeypatch, [pr(state="CLOSED")])
    assert code == pr_wait.CLOSED
    assert "CLOSED" in last_line(capsys)


@pytest.mark.parametrize("overrides", [{"mergeable": "CONFLICTING"}, {"mergeStateStatus": "DIRTY"}])
def test_conflict_exits_while_checks_pending(monkeypatch, clock, capsys, overrides):
    del clock
    code, _ = run(monkeypatch, [pr(statusCheckRollup=[RUNNING], **overrides)])
    assert code == pr_wait.CONFLICT
    assert "rebase onto the base branch" in last_line(capsys)


def test_failed_checks_listed(monkeypatch, clock, capsys):
    del clock
    rollup = [
        PASS,
        {"name": "lint", "status": "COMPLETED", "conclusion": "FAILURE"},
        {"context": "ci/legacy", "state": "ERROR"},
        {"name": "build", "status": "COMPLETED", "conclusion": "TIMED_OUT"},
    ]
    code, _ = run(monkeypatch, [pr(statusCheckRollup=rollup)])
    assert code == pr_wait.CHECKS_FAILED
    line = last_line(capsys)
    assert "build, ci/legacy, lint" in line
    assert "test" not in line.split("failed checks:")[1]


def test_pending_then_ready(monkeypatch, clock, capsys):
    rollup = [RUNNING, {"context": "ci/x", "state": "PENDING"}]
    code, fake = run(
        monkeypatch, [pr(statusCheckRollup=rollup), pr(statusCheckRollup=rollup), pr()]
    )
    assert code == pr_wait.OK
    assert clock[0] == 1060
    assert not fake.merges()
    out = capsys.readouterr().out
    assert "#1 checks 0/2 passed=0 failed=0 pending=2" in out
    assert "#3 checks 1/1 passed=1 failed=0 pending=0" in out
    assert "#2" not in out
    assert out.strip().splitlines()[-1] == f"pr-wait: READY: {URL}: ready to merge"


@pytest.mark.parametrize("overrides", [{"mergeable": "UNKNOWN"}, {"mergeStateStatus": "UNKNOWN"}])
def test_unknown_mergeability_waits(monkeypatch, clock, overrides):
    code, _ = run(monkeypatch, [pr(**overrides), pr()])
    assert code == pr_wait.OK
    assert clock[0] == 1030


def test_no_checks_waits_for_settle(monkeypatch, clock):
    code, _ = run(monkeypatch, [pr(statusCheckRollup=[])], argv=["--settle", "100", "7"])
    assert code == pr_wait.OK
    assert clock[0] == 1120


def test_neutral_and_skipped_pass(monkeypatch, clock):
    del clock
    rollup = [
        {"name": "a", "status": "COMPLETED", "conclusion": "NEUTRAL"},
        {"name": "b", "status": "COMPLETED", "conclusion": "SKIPPED"},
        {"context": "c", "state": "SUCCESS"},
    ]
    code, _ = run(monkeypatch, [pr(statusCheckRollup=rollup, mergeStateStatus="UNSTABLE")])
    assert code == pr_wait.OK


def test_behind(monkeypatch, clock, capsys):
    del clock
    code, _ = run(monkeypatch, [pr(mergeStateStatus="BEHIND")])
    assert code == pr_wait.BEHIND
    assert "gh pr update-branch" in last_line(capsys)


@pytest.mark.parametrize("state", ["BLOCKED", "DRAFT"])
def test_blocked(monkeypatch, clock, capsys, state):
    del clock
    code, _ = run(monkeypatch, [pr(mergeStateStatus=state)])
    assert code == pr_wait.BLOCKED
    assert f"mergeStateStatus={state}" in last_line(capsys)


def test_timeout(monkeypatch, clock, capsys):
    code, _ = run(
        monkeypatch,
        [pr(statusCheckRollup=[RUNNING])],
        argv=["--timeout", "90", "--interval", "30", "7"],
    )
    assert code == pr_wait.TIMEOUT
    assert clock[0] == 1090
    line = last_line(capsys)
    assert line.startswith(f"pr-wait: TIMEOUT: {URL}: gave up after 1:30")
    assert "pending=1" in line


def test_heartbeat(monkeypatch, clock, capsys):
    del clock
    run(
        monkeypatch,
        [pr(statusCheckRollup=[RUNNING])],
        argv=["--timeout", "700", "--interval", "100", "7"],
    )
    progress = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[")]
    assert [line.split()[0] for line in progress] == ["[0:00]", "[5:00]", "[10:00]"]


def test_head_change_logged(monkeypatch, clock, capsys):
    del clock
    code, _ = run(monkeypatch, [pr(statusCheckRollup=[RUNNING]), pr(headRefOid=NEW_SHA)])
    assert code == pr_wait.OK
    assert f"head moved {SHA} -> {NEW_SHA}" in capsys.readouterr().out


@pytest.mark.parametrize("method", ["squash", "merge", "rebase"])
def test_merge_success(monkeypatch, clock, capsys, method):
    del clock
    code, fake = run(
        monkeypatch, [pr(), pr(state="MERGED")], argv=["--merge", "--method", method, "7"]
    )
    assert code == pr_wait.OK
    assert fake.merges() == [
        ["pr", "merge", URL, f"--{method}", "--delete-branch", "--match-head-commit", SHA]
    ]
    assert last_line(capsys).startswith(f"pr-wait: MERGED: {URL}")


def test_merge_queued_waits_without_remerging(monkeypatch, clock):
    code, fake = run(monkeypatch, [pr(), pr(), pr(), pr(state="MERGED")], argv=["--merge", "7"])
    assert code == pr_wait.OK
    assert len(fake.merges()) == 1
    assert clock[0] == 1060


def test_merge_failure(monkeypatch, clock, capsys):
    del clock
    code, _ = run(
        monkeypatch, [pr()], argv=["--merge", "7"], merge_rc=1, merge_stderr="not allowed"
    )
    assert code == pr_wait.ERROR
    captured = capsys.readouterr()
    assert "not allowed" in captured.err
    assert "MERGE_FAILED" in captured.out.strip().splitlines()[-1]


def test_merge_failure_after_push_keeps_waiting(monkeypatch, clock):
    del clock
    views = [
        pr(),
        pr(headRefOid=NEW_SHA, statusCheckRollup=[RUNNING]),
        pr(headRefOid=NEW_SHA),
        pr(headRefOid=NEW_SHA, state="MERGED"),
    ]
    code, fake = run(monkeypatch, views, argv=["--merge", "7"], merge_rc=1)
    assert code == pr_wait.OK
    assert [call[-1] for call in fake.merges()] == [SHA, NEW_SHA]


def test_gh_error_first_poll(monkeypatch, clock, capsys):
    del clock
    code, _ = run(monkeypatch, ["no pull requests found"])
    assert code == pr_wait.ERROR
    captured = capsys.readouterr()
    assert "no pull requests found" in captured.err
    assert captured.out.startswith("pr-wait: ERROR: 7:")


def test_gh_error_later_poll(monkeypatch, clock, capsys):
    del clock
    code, _ = run(monkeypatch, [pr(statusCheckRollup=[RUNNING]), "HTTP 502"])
    assert code == pr_wait.ERROR
    assert "HTTP 502" in capsys.readouterr().err


def test_lock_contention(monkeypatch, clock, tmp_path, capsys):
    del clock
    os.makedirs(tmp_path / "pr-wait")
    with open(tmp_path / "pr-wait" / "acme-widget-7.lock", "w", encoding="utf-8") as held:
        held.write("4242\n")
        held.flush()
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, fake = run(monkeypatch, [pr()])
    assert code == pr_wait.ALREADY_WATCHING
    assert f"already watching {URL} (pid 4242)" in last_line(capsys)
    assert len(fake.calls) == 1


def test_lock_records_pid_and_releases(monkeypatch, clock, tmp_path):
    del clock
    seen = []
    lock = tmp_path / "pr-wait" / "acme-widget-7.lock"

    def record(seconds):
        del seconds
        seen.append(lock.read_text(encoding="utf-8").strip())

    monkeypatch.setattr(pr_wait, "sleep", record)
    run(monkeypatch, [pr(statusCheckRollup=[RUNNING]), pr()])
    assert seen == [str(os.getpid())]
    code, _ = run(monkeypatch, [pr()])
    assert code == pr_wait.OK


def test_lock_key():
    assert pr_wait.lock_key(URL + "/") == "acme-widget-7"


def test_parse_args_defaults():
    args = pr_wait.parse_args(["feature-branch"])
    assert (args.pr, args.repo, args.merge, args.method) == (
        "feature-branch",
        None,
        False,
        "squash",
    )
    assert (args.timeout, args.interval, args.settle) == (3600, 30, 120)


def test_parse_args_rejects_unknown_method(capsys):
    with pytest.raises(SystemExit) as exc:
        pr_wait.parse_args(["--method", "fast", "7"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_help_lists_exit_codes(capsys):
    with pytest.raises(SystemExit):
        pr_wait.parse_args(["--help"])
    out = capsys.readouterr().out
    assert "8  another pr-wait already watches this PR" in out


def test_real_gh_wrapper(monkeypatch, tmp_path):
    fake = tmp_path / "gh"
    fake.write_text('#!/bin/sh\necho "$@"\necho oops >&2\nexit 3\n', encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    proc = pr_wait.gh(["pr", "view", "7"])
    assert (proc.returncode, proc.stdout, proc.stderr) == (3, "pr view 7\n", "oops\n")
