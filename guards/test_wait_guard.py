"""Tests for the wait_guard PreToolUse guard, many generated from the waiter registry."""

import io
import json
import re
import subprocess
import sys

import pytest

import hooktest
import wait_guard
import waiters
from hooktest import bash, codex_bash, reason

REG = waiters.load()
BOUNDED = "timeout <seconds> bash -c 'until <cond>; do sleep 5; done'"
INVOCATIONS = {name: re.sub(r"<[^>]+>", "x", w["usage"]) for name, w in REG.waiters.items()}


def pattern(*command):
    """The key of the first registry pattern whose command is command."""
    for name, waiter in REG.waiters.items():
        for i, entry in enumerate(waiter["replaces"]):
            if entry["command"] == list(command):
                return f"{name}:{i}"
    raise KeyError(command)


def poll(*command):
    return f"poll:{REG.probe(list(command))}"


def slept(*command):
    return f"sleep:{REG.probe(list(command))}"


PGREP, PKILL, PS = pattern("pgrep"), pattern("pkill"), pattern("ps")
WATCH, PR_WATCH, MERGE = pattern("watch"), pattern("gh", "pr"), pattern("gh", "pr", "merge")
RUN_WATCH = pattern("gh", "run", "watch")


@pytest.fixture(name="scratch")
def scratch_fixture(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    root.mkdir()
    monkeypatch.setattr(wait_guard, "SCRATCH", str(root))
    return root


def run(payload, monkeypatch, capsys):
    return hooktest.drive(wait_guard.main, payload, monkeypatch, capsys)


def keys(command, cwd="/work"):
    """Violation keys, a probe's concrete suggestion dropped (tested on its own)."""
    return {key.partition("=")[0] for key in wait_guard.violations(bash(command, cwd))}


def claude(command, cwd, background=None):
    tool_input = {"command": command, "description": "d"}
    if background is not None:
        tool_input["run_in_background"] = background
    return {
        "session_id": "s",
        "transcript_path": "/home/u/.claude/projects/p/s.jsonl",
        "cwd": str(cwd),
        "permission_mode": "default",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": tool_input,
        "tool_use_id": "toolu_1",
    }


def bullets(detail):
    return [line for line in detail.splitlines() if line.startswith("- ")]


REAL = [
    (
        "cd /scratch/x/xumer && gh pr merge 38 --squash --delete-branch 2>&1 | tail -1; "
        "git worktree remove --force .claude/worktrees/resetretry 2>/dev/null",
        {MERGE, "hidden:gh pr merge|tail"},
    ),
    (
        "git worktree remove .claude/worktrees/rel-087 && git branch -D rel-087 >/dev/null; "
        "timeout 900 gh run watch 50552866495 --exit-status >/dev/null && echo release",
        {RUN_WATCH},
    ),
    (
        "timeout 1800 gh run watch 50550566484 -R anarkiwi/agent-guards --exit-status "
        '>/dev/null 2>&1; echo "release exit=$?"',
        {RUN_WATCH},
    ),
    (
        "sleep 60; curl -s https://pypi.org/pypi/awhbitahl/0.8.7/json | head -c 300; echo; "
        "curl -s https://pypi.org/simple/awhbitahl/ | grep -o 'awhbitahl-0.8.7[^\"<#]*'",
        {slept("curl")},
    ),
    (
        "git status --short | head -3; git log --oneline -2; "
        "git push -q origin synth-findings 2>&1 | tail -1; git ls-remote origin synth-findings",
        {"hidden:git push|tail"},
    ),
]


@pytest.mark.parametrize("command,expected", REAL)
def test_real_hand_rolled_waits(command, expected, monkeypatch, capsys):
    assert keys(command) == expected
    detail = reason(run(bash(command, "/work"), monkeypatch, capsys))
    assert len(bullets(detail)) == len(expected)
    assert "agent-wait" in detail


@pytest.mark.parametrize(
    "command,expected",
    [
        ("until ! pgrep -f train.py; do sleep 10; done", {PGREP, "unbounded"}),
        ("while pgrep --full x >/dev/null; do :; done", {PGREP}),
        ("while pgrep -af x; do :; done", {PGREP}),
        ("for i in 1 2; do pkill -f x; done", {PKILL}),
        ("while ps aux | grep -q foo; do sleep 5; done", {PS, "unbounded"}),
        (
            "while true; do gh pr view 5 --json state; sleep 30; done",
            {poll("gh", "pr"), "unbounded"},
        ),
        ("for i in $(seq 60); do gh pr checks 3 && break; sleep 30; done", {poll("gh", "pr")}),
        ("for i in 1 2; do gh -R o/r run view 9; sleep 5; done", {poll("gh", "run")}),
        ("for i in 1 2; do gh --repo o/r api x; sleep 5; done", {poll("gh", "api")}),
        ("for t in 1 2 3; do gh pr view 1 && break; sleep 30; done", {poll("gh", "pr")}),
        ("for ((;;)); do gh pr view 1; sleep 30; done", {poll("gh", "pr"), "unbounded"}),
        ("for (( ; ; )); do sleep 1; done", {"unbounded"}),
        ("for ((i=0; i<9; i++)); do gh api x; done", {poll("gh", "api")}),
        ("while true; do for r in a b; do gh api x; done; done", {poll("gh", "api")}),
        ("watch 'for r in a b; do gh api $r; done'", {WATCH, poll("gh", "api")}),
        ("gh pr checks 7 --watch", {PR_WATCH}),
        ("gh -R o/r pr checks 7 --watch --interval 30", {PR_WATCH}),
        ("watch -n 30 gh pr checks 7", {WATCH, poll("gh", "pr")}),
        ("watch --interval=5 -d 'pgrep -f x'", {WATCH, PGREP}),
        ("watch -n 5 ls", {WATCH}),
        ("until [ -f out ]; do sleep 5; done", {"unbounded"}),
        ("while true\ndo\n  sleep 5\ndone > log 2>&1", {"unbounded"}),
        ("while :; do timeout 5 sleep 1; done", {"unbounded"}),
        ("while true; do # wait\n  sleep 5\ndone", {"unbounded"}),
        ("gh pr checks 7 \\\n  --watch", {PR_WATCH}),
        ("gh run view 9 --watch", {pattern("gh")}),
        ("gh run watch 9 --exit-status", {RUN_WATCH}),
        ("while true; do for i in 1 2; do sleep 1; done; done", {"unbounded"}),
        ("for i in 1 2; do while true; do sleep 1; done; done", {"unbounded"}),
        ("for i in 1 2; do while true; do gh pr view 1; done; done", {poll("gh", "pr")}),
        ("bash -c 'while pgrep -f x; do sleep 1; done'", {PGREP, "unbounded"}),
        ("sh -ec 'until test -f x; do sleep 1; done'", {"unbounded"}),
        ("while true; do bash -c 'sleep 1'; done", {"unbounded"}),
        ("while true; do nohup env A=1 nice -n 5 ps aux; done", {PS}),
        ("while true; do nice -- ps; done", {PS}),
        ("while true; do pgrep foo; done < /dev/null", {poll("pgrep")}),
        ("while true; do X=1 sudo -u root setsid pgrep -f x; done", {PGREP}),
        ("while true; do stdbuf -o L gh api x; done", {poll("gh", "api")}),
        ("if true; then while sleep 1; do :; done; fi", {"unbounded"}),
        ("cat <<EOF\nlist\nEOF\nwhile true; do sleep 1; done", {"unbounded"}),
        ("cat <<-'X'\n\tdata\n\tX\nuntil [ -f a ]; do sleep 1; done", {"unbounded"}),
        ('until [ "$n" = 5 ]; do sleep 1; done', {"unbounded"}),
        ("timeout 600 bash -c 'until curl -sf x; do sleep 15; done'", {poll("curl")}),
        ("sleep 1m && docker manifest inspect ghcr.io/o/i:1", {slept("docker", "manifest")}),
        ("sleep 15s; bash -c 'npm view x@1 version'", {slept("npm", "view")}),
        ("sleep infinity; pgrep x", {slept("pgrep")}),
        ("git push 2>&1 | tail -1", {"hidden:git push|tail"}),
        ("git -C r push -q |& grep -v hint", {"hidden:git push|grep"}),
        ("set -o pipefail; bash -c 'git push | tail -1'", set()),
        ("set -o pipefail; set +o pipefail; git push | tail -1", {"hidden:git push|tail"}),
        ("bash -c 'docker push i 2>&1 | tail -2'", {"hidden:docker push|tail"}),
        ("uv publish 2>&1 | sed 1d", {"hidden:uv publish|sed"}),
    ],
)
def test_denied(command, expected):
    assert keys(command) == expected


def test_scratch_inotify(scratch, tmp_path):
    assert keys(f"inotifywait -e close_write {scratch}/x/out") == {"inotify"}
    assert keys(f"cd {scratch} && inotifywait -t 5 --format=%w out") == {"inotify"}
    assert keys("inotifywait out", scratch) == {"inotify"}
    assert not keys("inotifywait out", tmp_path)
    assert not keys(f"inotifywait -e modify --fromfile {scratch}/list")
    nested = f"until ! pgrep -f a; do gh pr view 1; inotifywait {scratch}/x; sleep 1; done"
    assert keys(nested) == {PGREP, poll("gh", "pr"), "unbounded", "inotify"}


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
        "gh pr view 5",
        "gh pr checks 7",
        "gh pr create --fill --base main",
        "gh pr merge 5 --disable-auto",
        "gh run view 9 --log-failed",
        "gh run list --workflow release.yml --limit 1",
        "git push -q",
        "git push -q origin b && git ls-remote origin b",
        "git status --short | head -3",
        "git push 2>&1 | tee push.log",
        "set -o pipefail; git push 2>&1 | tail -1",
        "set -euo pipefail\ngit push 2>&1 | tail -1",
        "bash -o pipefail -c 'git push 2>&1 | tail -1'",
        "bash --norc -euo pipefail -c 'git push | tail -1'",
        "sleep 2",
        "sleep 30",
        "sleep 30; echo done",
        "sleep 5; curl -s https://pypi.org/simple/x/",
        "sleep soon; curl x",
        "curl -s https://pypi.org/pypi/x/json | head -c 300",
        "curl -sf x; sleep 30",
        "while read u; do curl -sO $u; done < urls",
        "while IFS= read -r u; do gh pr view $u; done < prs",
        "for u in a b; do curl -sO $u; done",
        "for f in *.py; do black $f; done",
        "for i in 1 2 3; do sleep 1; done",
        'for f in a.md b.md; do gh api "repos/o/r/contents/docs/$f" --jq .content; done',
        "for r in x y; do gh api -X PATCH repos/o/$r -F a=b; done",
        "for r in x y; do for p in 1 2; do gh pr view $p -R o/$r; done; done",
        "for ((i=0; i<3; i++)); do sleep 1; done",
        "gh pr view 1; for i in 1 2; do echo $i; done",
        "while read l; do echo $l; done < file",
        "pr-wait 5 --merge",
        "agent-wait pr 5 --merge",
        "inotifywait /tmp/x",
        "bash script.sh",
        "bash -c",
        "bash -x",
        "bash -o",
        "timeout",
        "X=1",
        "done",
        "cat > a.sh <<'EOF'\nwhile true; do sleep 1; done\nEOF",
        "python3 - <<EOF\nwhile x:\n    gh pr view\nEOF\necho ok",
        "n=0; until [ $n -ge 5 ]; do n=$((n+1)); sleep 1; done",
        "while [[ $i -lt 10 ]]; do sleep 1; i=$((i+1)); done",
        "until ! pgrep -f 'unterminated",
        "",
    ],
)
def test_allowed(command):
    assert not keys(command)


@pytest.mark.parametrize(
    "name,index", [(n, i) for n, w in REG.waiters.items() for i in range(len(w["replaces"]))]
)
def test_every_registry_pattern_denies(name, index, monkeypatch, capsys):
    entry = REG.waiters[name]["replaces"][index]
    command = " ".join(entry["command"] + entry.get("any_flag", [])[:1] + ["arg"])
    if "with" in entry:
        assert not {k for k in keys(command) if k.startswith(f"{name}:")}
        example = " ".join(REG.waiting[entry["with"]][0]["command"])
        command = f"P=$({command}); {example} --pid=$P"
    if "loop" in entry:
        command = f"while true; do {command}; done"
    found = keys(command)
    assert f"{name}:{index}" in found
    detail = reason(run(bash(command, "/work"), monkeypatch, capsys))
    assert REG.waiters[name]["usage"] in detail and entry["why"] in detail
    for flag in entry.get("unless_flag", []):
        assert not keys(f"{command} {flag}")


@pytest.mark.parametrize("index", range(len(REG.waiting["probes"])))
def test_every_probe_denies_polling_and_sleeping(index, monkeypatch, capsys):
    probe = REG.waiting["probes"][index]
    words = probe["what"].strip("`") if "match" in probe else " ".join(probe["command"]) + " q"
    claimed = [key for key, entry in REG.replaced(words.split()) if "with" not in entry][:1]
    assert keys(f"while true; do {words}; done") == (set(claimed) or {f"poll:{index}"})
    delay = f"sleep {REG.sleep_seconds}; {words}"
    assert keys(delay) == {f"sleep:{index}"}
    detail = reason(run(bash(delay, "/work"), monkeypatch, capsys))
    assert REG.waiters[probe["waiter"]]["usage"] in detail
    assert not keys(f"sleep {REG.sleep_seconds / 2}; {words}")
    assert not keys(words)


@pytest.mark.parametrize("words", REG.waiting["state_changing"])
def test_every_state_changing_command_piped_into_a_filter_denies(words, monkeypatch, capsys):
    command = " ".join(words)
    for sink in sorted(REG.filters):
        assert f"hidden:{command}|{sink}" in keys(f"{command} x 2>&1 | {sink} -n 1")
        assert f"hidden:{command}|{sink}" not in keys(f"set -o pipefail; {command} | {sink}")
    detail = reason(run(bash(f"{command} | tail -1", "/work"), monkeypatch, capsys))
    assert f"agent-wait cmd -- {command} ..." in detail


@pytest.mark.parametrize("name", sorted(REG.waiters))
def test_every_waiter_in_the_background_is_allowed(name, monkeypatch, capsys):
    command = INVOCATIONS[name]
    assert run(claude(command, "/work", background=True), monkeypatch, capsys) == ""
    assert run(codex_bash(command, "/work"), monkeypatch, capsys) == ""
    assert run(bash(command, "/work"), monkeypatch, capsys) == ""
    detail = reason(run(claude(command, "/work"), monkeypatch, capsys))
    assert "run_in_background" in detail
    assert reason(run(claude(command, "/work", background=False), monkeypatch, capsys))


def test_help_runs_in_the_foreground(monkeypatch, capsys):
    assert run(claude("agent-wait --help", "/w"), monkeypatch, capsys) == ""
    assert run(claude("pr-wait -h", "/w"), monkeypatch, capsys) == ""
    assert run(claude("echo agent-wait", "/w"), monkeypatch, capsys) == ""


def test_fixed_messages_name_their_replacements(scratch, monkeypatch, capsys):
    detail = reason(run(bash("until [ -f a ]; do sleep 1; done", "/w"), monkeypatch, capsys))
    assert BOUNDED in detail and REG.waiters["pid"]["usage"] in detail
    detail = reason(run(bash(f"inotifywait {scratch}/x", "/w"), monkeypatch, capsys))
    assert f"under {scratch}:" in detail and BOUNDED in detail


def test_repeated_violation_listed_once(monkeypatch, capsys):
    command = "while pgrep -f a; do sleep 1; done; until pgrep -f b; do sleep 1; done"
    detail = reason(run(bash(command, "/w"), monkeypatch, capsys))
    assert len(bullets(detail)) == 2
    assert detail.count("PID self-match") == 1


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
    assert REG.waiters["pr"]["usage"] in reason(out)


def test_policy_from_the_environment(tmp_path, monkeypatch, capsys):
    policy = json.loads(waiters.policy_path().read_text(encoding="utf-8"))
    policy["waiters"][0]["usage"] = "agent-wait pr <PR> --merge --custom"
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setenv(waiters.POLICY_ENV, str(path))
    detail = reason(run(bash("gh pr merge 1", "/w"), monkeypatch, capsys))
    assert "--merge --custom" in detail


def test_codex_bash_payload(monkeypatch, capsys):
    polled = codex_bash("while true; do gh pr view 1; sleep 5; done", "/w")
    detail = reason(run(polled, monkeypatch, capsys))
    assert "GitHub polling" in detail and "Unbounded wait loop" in detail
    finite = codex_bash("for r in x y; do gh api -X PATCH repos/o/$r -F a=b; done", "/w")
    assert run(finite, monkeypatch, capsys) == ""


def test_polling_only_pattern(tmp_path, monkeypatch):
    policy = json.loads(waiters.policy_path().read_text(encoding="utf-8"))
    entry = {"command": ["gh", "pr", "status"], "loop": "polling", "what": "w", "why": "polled"}
    policy["waiters"][0]["replaces"].append(entry)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setenv(waiters.POLICY_ENV, str(path))
    key = f"pr:{len(policy['waiters'][0]['replaces']) - 1}"
    assert keys("while true; do gh pr status; done") == {key}
    assert keys("for x in a b; do gh pr status; done") == set()
    assert keys("gh pr status") == set()
    assert keys("while true; do for x in a; do gh pr status; done; done") == {key}


def raw(command):
    return list(wait_guard.violations(bash(command, "/work")))


WAITER_WAIT = 'timeout 3000 tail --pid=$(pgrep -nf "pr-wait 46 --merge" || echo 1) -f /dev/null'


def feeds(*command):
    """The key of the pid pattern for command that applies beside a PID wait."""
    for i, entry in enumerate(REG.waiters["pid"]["replaces"]):
        if entry["command"] == list(command) and "with" in entry:
            return f"pid:{i}"
    raise KeyError(command)


def test_waiting_on_a_waiter_by_pattern_is_denied(monkeypatch, capsys):
    assert keys(WAITER_WAIT) == {feeds("pgrep"), "watcher"}
    detail = reason(run(claude(WAITER_WAIT, "/w", background=True), monkeypatch, capsys))
    assert "Capture `$!` at launch" in detail and "completion notification" in detail
    assert REG.waiters["pid"]["usage"] in detail and "Waiting on a waiter" in detail
    assert "`agent-wait list`" in detail


@pytest.mark.parametrize(
    "command,expected",
    [
        ("kill -0 $(pidof foo)", {feeds("pidof")}),
        ("P=$(pgrep -f x); while kill -0 $P; do sleep 1; done", {feeds("pgrep"), "unbounded"}),
        ("test -d /proc/$(pgrep --full train)", {feeds("pgrep")}),
        ("waitpid $(ps aux | grep job | awk '{print $2}')", {feeds("ps")}),
        (
            "pkill -f old; P=$(pgrep -f new); tail --pid=$P -f /dev/null",
            {feeds("pkill"), feeds("pgrep")},
        ),
        ("agent-wait pr 5 --merge & wait $!", {"watcher"}),
        ("pr-wait 5 & tail --pid=$! -f /dev/null", {"watcher"}),
        ("agent-wait cmd -- pr-wait 5", {"watcher"}),
        ("agent-wait pid $(pgrep -f pr-wait)", {feeds("pgrep"), "watcher"}),
        (
            "tail --pid=$(cat $XDG_RUNTIME_DIR/agent-wait/pr.json | jq .pid) -f /dev/null",
            {"watcher"},
        ),
        ("bash -c 'tail --pid=$(pgrep -f agent-wait) -f /dev/null'", {feeds("pgrep"), "watcher"}),
    ],
)
def test_pid_lookups_and_waits_on_waiters(command, expected):
    assert keys(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "PID=$!; tail --pid=$PID -f /dev/null",
        "sleep 30 & PID=$!; agent-wait pid $PID",
        "agent-wait pid 1234",
        "agent-wait list",
        "agent-wait list --json; tail --pid=$PID -f /dev/null",
        "agent-wait stop pr 48",
        "agent-wait cmd -- make -j8",
        "gh issue view 5",
        "pgrep -f foo; echo done",
        "ps aux | grep foo",
        "make & make docs & wait",
        "kill -TERM $(pgrep -f old-server)",
    ],
)
def test_pid_waits_without_a_lookup_are_allowed(command):
    assert not keys(command)


@pytest.mark.parametrize(
    "command",
    ["agent-wait list", "agent-wait list --json", "agent-wait stop 1234", "agent-wait --help"],
)
def test_watcher_controls_run_in_the_foreground(command, monkeypatch, capsys):
    assert run(claude(command, "/w"), monkeypatch, capsys) == ""
    assert run(claude(command, "/w", background=False), monkeypatch, capsys) == ""


@pytest.mark.parametrize(
    "command,concrete",
    [
        (
            "while ! gh issue view 5 --json state | grep -q CLOSED; do sleep 30; done",
            "agent-wait issue 5 --until closed",
        ),
        ("sleep 60; gh api repos/o/r/issues/5/comments", "agent-wait issue 5 --until comment"),
        ("sleep 60; gh api repos/o/r/issues/9", "agent-wait issue 9 --until closed"),
        (
            "for i in 1 2; do gh -R o/r pr view 5 --json reviews; sleep 9; done",
            "agent-wait review 5 --until approved -R o/r",
        ),
        ("sleep 60; gh api repos/o/r/pulls/5/reviews", "agent-wait review 5"),
        ("sleep 30; gh release view v1.0", "agent-wait release v1.0"),
        ("sleep 30; gh api repos/o/r/releases/tags/v2", "agent-wait release v2"),
        ("sleep 30; gh api repos/o/r/actions/runs/77/jobs", "agent-wait run 77"),
        ("while true; do gh pr checks 7; sleep 5; done", "agent-wait pr 7 --merge"),
        ("sleep 30; gh --repo a/b run view 9 --json status", "agent-wait run 9 -R a/b"),
    ],
)
def test_denials_name_the_concrete_waiter(command, concrete, monkeypatch, capsys):
    detail = reason(run(bash(command, "/w"), monkeypatch, capsys))
    assert f"`{concrete}`" in detail


def test_probes_without_their_fields_name_the_usage(monkeypatch, capsys):
    detail = reason(run(bash("sleep 30; gh run list --limit 1", "/w"), monkeypatch, capsys))
    assert f"Use `{REG.waiters['run']['usage']}` instead" in detail
    assert [key for key in raw("sleep 30; gh api repos/o/r/actions/workflows") if "=" in key] == []
