"""Tests for the wait_guard PreToolUse guard."""

import io
import json
import subprocess
import sys

import pytest

import hooktest
import wait_guard
from hooktest import bash, codex_bash, reason

PID = "tail --pid=$PID -f /dev/null"
PR_WAIT = "pr-wait <PR> [--merge]"
BOUNDED = "timeout <seconds> bash -c 'until <cond>; do sleep 5; done'"


@pytest.fixture(name="scratch")
def scratch_fixture(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    root.mkdir()
    monkeypatch.setattr(wait_guard, "SCRATCH", str(root))
    return root


def run(payload, monkeypatch, capsys):
    return hooktest.drive(wait_guard.main, payload, monkeypatch, capsys)


def bullets(detail):
    return [line for line in detail.splitlines() if line.startswith("- ")]


@pytest.mark.parametrize(
    "command,rules",
    [
        ("until ! pgrep -f train.py; do sleep 10; done", {"pid", "unbounded"}),
        ("while pgrep --full x >/dev/null; do :; done", {"pid"}),
        ("while pgrep -af x; do :; done", {"pid"}),
        ("for i in 1 2; do pkill -f x; done", {"pid"}),
        ("while ps aux | grep -q foo; do sleep 5; done", {"pid", "unbounded"}),
        ("while true; do gh pr view 5 --json state; sleep 30; done", {"gh", "unbounded"}),
        ("for i in $(seq 60); do gh pr checks 3 && break; sleep 30; done", {"gh"}),
        ("for i in 1 2; do gh -R o/r run view 9; sleep 5; done", {"gh"}),
        ("for i in 1 2; do gh --repo o/r api x; sleep 5; done", {"gh"}),
        ("for t in 1 2 3; do gh pr view 1 && break; sleep 30; done", {"gh"}),
        ("for ((;;)); do gh pr view 1; sleep 30; done", {"gh", "unbounded"}),
        ("for (( ; ; )); do sleep 1; done", {"unbounded"}),
        ("for ((i=0; i<9; i++)); do gh api x; done", {"gh"}),
        ("while true; do for r in a b; do gh api x; done; done", {"gh"}),
        ("watch 'for r in a b; do gh api $r; done'", {"gh"}),
        ("gh pr checks 7 --watch", {"gh"}),
        ("gh -R o/r pr checks 7 --watch --interval 30", {"gh"}),
        ("watch -n 30 gh pr checks 7", {"gh"}),
        ("watch --interval=5 -d 'pgrep -f x'", {"pid"}),
        ("until [ -f out ]; do sleep 5; done", {"unbounded"}),
        ("while true\ndo\n  sleep 5\ndone > log 2>&1", {"unbounded"}),
        ("while :; do timeout 5 sleep 1; done", {"unbounded"}),
        ("while true; do # wait\n  sleep 5\ndone", {"unbounded"}),
        ("gh pr checks 7 \\\n  --watch", {"gh"}),
        ("while true; do for i in 1 2; do sleep 1; done; done", {"unbounded"}),
        ("for i in 1 2; do while true; do sleep 1; done; done", {"unbounded"}),
        ("for i in 1 2; do while true; do gh pr view 1; done; done", {"gh"}),
        ("bash -c 'while pgrep -f x; do sleep 1; done'", {"pid", "unbounded"}),
        ("sh -ec 'until test -f x; do sleep 1; done'", {"unbounded"}),
        ("while true; do bash -c 'sleep 1'; done", {"unbounded"}),
        ("while true; do nohup env A=1 nice -n 5 ps aux; done", {"pid"}),
        ("while true; do nice -- ps; done", {"pid"}),
        ("while true; do X=1 sudo -u root setsid pgrep -f x; done", {"pid"}),
        ("while true; do stdbuf -o L gh api x; done", {"gh"}),
        ("if true; then while sleep 1; do :; done; fi", {"unbounded"}),
        ("inotifywait -e close_write S/x/out", {"inotify"}),
        ("cd S && inotifywait -t 5 --format=%w out", {"inotify"}),
        ("cat <<EOF\nlist\nEOF\nwhile true; do sleep 1; done", {"unbounded"}),
        ("cat <<-'X'\n\tdata\n\tX\nuntil [ -f a ]; do sleep 1; done", {"unbounded"}),
        ('until [ "$n" = 5 ]; do sleep 1; done', {"unbounded"}),
        (
            "until ! pgrep -f a; do gh pr view 1; inotifywait S/x; sleep 1; done",
            {"pid", "gh", "unbounded", "inotify"},
        ),
    ],
)
def test_denied(scratch, command, rules, monkeypatch, capsys):
    command = command.replace("S/", f"{scratch}/").replace("cd S", f"cd {scratch}")
    detail = reason(run(bash(command, scratch.parent), monkeypatch, capsys))
    lines = bullets(detail)
    assert len(lines) == len(rules)
    assert ("PID self-match" in detail) == ("pid" in rules)
    assert ("GitHub polling" in detail) == ("gh" in rules)
    assert ("Unbounded wait loop" in detail) == ("unbounded" in rules)
    assert ("inotifywait under" in detail) == ("inotify" in rules)
    if "pid" in rules:
        assert PID in detail and "run_in_background" in detail
    if "gh" in rules:
        assert PR_WAIT in detail
    if "unbounded" in rules or "inotify" in rules:
        assert BOUNDED in detail
    if "inotify" in rules:
        assert f"under {scratch}:" in detail


@pytest.mark.parametrize(
    "command",
    [
        "timeout 600 bash -c 'until [ -f out ]; do sleep 5; done'",
        "timeout -k 5 --signal=INT 600 sh -c 'while true; do sleep 1; done'",
        "timeout 60 bash -c 'while true\ndo sleep 1\ndone'",
        "tail --pid=123 -f /dev/null",
        "sleep 5 & PID=$!; tail --pid=$PID -f /dev/null",
        "pgrep -f foo",
        "ps aux | grep foo",
        "while true; do pgrep foo; done < /dev/null",
        "gh pr view 5",
        "gh pr checks 7",
        "gh run watch 9 --exit-status",
        "for f in *.py; do black $f; done",
        "for i in 1 2 3; do sleep 1; done",
        'for f in a.md b.md; do gh api "repos/o/r/contents/docs/$f" --jq .content; done',
        "for r in x y; do gh api -X PATCH repos/o/$r -F a=b; done",
        "for r in x y; do for p in 1 2; do gh pr view $p -R o/$r; done; done",
        "for ((i=0; i<3; i++)); do sleep 1; done",
        "gh pr view 1; for i in 1 2; do echo $i; done",
        "while read l; do echo $l; done < file",
        "pr-wait 5 --merge",
        "inotifywait /tmp/x",
        "inotifywait -e modify --fromfile S/list",
        "bash script.sh",
        "bash -c",
        "bash -x",
        "timeout",
        "X=1",
        "done",
        "watch -n 5 ls",
        "cat > a.sh <<'EOF'\nwhile true; do sleep 1; done\nEOF",
        "python3 - <<EOF\nwhile x:\n    gh pr view\nEOF\necho ok",
        "n=0; until [ $n -ge 5 ]; do n=$((n+1)); sleep 1; done",
        "while [[ $i -lt 10 ]]; do sleep 1; i=$((i+1)); done",
        "until ! pgrep -f 'unterminated",
        "",
    ],
)
def test_allowed(scratch, command, monkeypatch, capsys):
    command = command.replace("S/", f"{scratch}/")
    assert run(bash(command, scratch.parent), monkeypatch, capsys) == ""


def test_repeated_violation_listed_once(scratch, monkeypatch, capsys):
    command = "while pgrep -f a; do sleep 1; done; until ps; do sleep 1; done"
    detail = reason(run(bash(command, scratch), monkeypatch, capsys))
    assert len(bullets(detail)) == 2
    assert detail.count("PID self-match") == 1


def test_relative_inotify_path_uses_cwd(scratch, tmp_path, monkeypatch, capsys):
    assert reason(run(bash("inotifywait out", scratch), monkeypatch, capsys))
    assert run(bash("inotifywait out", tmp_path), monkeypatch, capsys) == ""


@pytest.mark.usefixtures("scratch")
def test_non_bash_and_bad_payload_allowed(monkeypatch, capsys):
    payload = {"tool_name": "Write", "tool_input": {"command": "gh pr checks 1 --watch"}}
    assert run(payload, monkeypatch, capsys) == ""
    assert run({}, monkeypatch, capsys) == ""
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert wait_guard.main() == 0
    assert capsys.readouterr().out == ""


def test_missing_cwd_uses_process_cwd(scratch, monkeypatch, capsys):
    monkeypatch.chdir(scratch)
    payload = {"tool_name": "Bash", "tool_input": {"command": "inotifywait out"}}
    assert reason(run(payload, monkeypatch, capsys))


def test_script_entrypoint(tmp_path):
    payload = bash("gh pr checks 7 --watch", tmp_path)
    out = subprocess.check_output(
        [sys.executable, wait_guard.__file__],
        input=json.dumps(payload),
        text=True,
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert PR_WAIT in reason(out)


def test_codex_bash_payload(scratch, monkeypatch, capsys):
    poll = codex_bash("while true; do gh pr view 1; sleep 5; done", scratch)
    detail = reason(run(poll, monkeypatch, capsys))
    assert "GitHub polling" in detail and "Unbounded wait loop" in detail
    finite = codex_bash("for r in x y; do gh api -X PATCH repos/o/$r -F a=b; done", scratch)
    assert run(finite, monkeypatch, capsys) == ""
