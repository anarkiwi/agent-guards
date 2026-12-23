"""Tests for the polling core: heartbeat cadence, watcher records and their cleanup, list
and stop, and orphan exit with real process trees."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import agent_wait
import watch_core as core

AGENT_WAIT = str(Path(agent_wait.__file__).resolve())
SUBREAPER = """
import ctypes, json, os, signal, subprocess, sys, time
ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)
records = os.path.join(os.environ["XDG_RUNTIME_DIR"], "agent-wait")
child = subprocess.Popen([sys.executable, "-c", sys.argv[1], *sys.argv[2:]])
deadline = time.monotonic() + 20
while time.monotonic() < deadline and not (
    os.path.isdir(records) and [n for n in os.listdir(records) if n.endswith(".json")]
):
    time.sleep(0.05)
watcher = json.load(open(os.path.join(records, [n for n in os.listdir(records) if n.endswith(".json")][0])))["pid"]
os.kill(child.pid, signal.SIGKILL)
child.wait()
while True:
    try:
        pid, status = os.waitpid(-1, 0)
    except ChildProcessError:
        break
    if pid == watcher:
        print(os.waitstatus_to_exitcode(status))
"""
PARENT = """
import subprocess, sys, time
subprocess.Popen([sys.executable, sys.argv[1], "pid", sys.argv[2], "--interval", "0.2"])
time.sleep(60)
"""
SESSION = """
import subprocess, sys, time
script = f"{sys.executable} {sys.argv[1]} pid {sys.argv[2]} --interval 0.2"
subprocess.Popen(["bash", "-c", script + "; echo exit=$? > " + sys.argv[3]])
time.sleep(60)
"""


def env():
    return {**os.environ, "PYTHONPATH": ""}


def wait_for(predicate, seconds=20):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def records():
    return [data for _, data in core.records()]


@pytest.fixture(name="sleeper")
def sleeper_fixture():
    with subprocess.Popen(["sleep", "60"]) as proc:
        yield proc
        proc.kill()


def test_durations():
    assert [core.duration(s) for s in (-1, 45, 61, 3599, 3600, 7500)] == [
        "0s",
        "45s",
        "1m",
        "59m",
        "1h00m",
        "2h05m",
    ]


def test_heartbeat_at_least_every_beat_and_at_each_change(clock, capsys):
    states = iter(["a"] * 2 + ["b"] * 20)
    watch = core.Watch("t", "k", "lab", "tgt", timeout=300, heartbeat=60)
    verdict = watch.run(lambda: core.Seen(next(states)), core.gaps(30))
    assert verdict.code == core.TIMEOUT and "gave up after 5m; last b" in verdict.advice
    lines = capsys.readouterr().err.splitlines()
    stamps = [line.split("]")[0].split("+")[1] for line in lines]
    assert stamps == ["0s", "1m", "2m", "3m", "4m", "5m"]
    assert lines[1].endswith("lab b")
    assert set(clock.naps) == {30}


def test_naps_never_exceed_the_heartbeat(clock):
    watch = core.Watch("t", "k", "lab", "tgt", timeout=600, heartbeat=60)
    watch.run(lambda: core.Seen("same"), core.gaps(10, 2, 500))
    assert max(clock.naps) == 60 and clock.naps[:3] == [10, 20, 40]


def test_a_record_lives_while_its_watcher_runs(capsys):
    seen = []

    def check():
        seen.append(records())
        return core.Seen("x", verdict=core.Verdict(0, "DONE", "ok"))

    watch = core.Watch("pr", "o/r#1", "pr#1", "url", fields={"repo": "o/r"})
    assert watch.run(check, core.gaps(1)).outcome == "DONE"
    data = seen[0][0]
    assert data["pid"] == os.getpid() and data["label"] == "pr#1" and data["repo"] == "o/r"
    assert data["state"] == "starting" and data["command"] == sys.argv
    assert not records()
    assert "pr#1 x" in capsys.readouterr().err


def test_interrupted_wait_releases_its_record():
    def check():
        raise core.Interrupted(core.Verdict(core.ORPHANED, "ORPHANED", "gone"))

    verdict = core.Watch("t", "k", "lab", "tgt").run(check, core.gaps(1), orphan=False)
    assert verdict.code == core.ORPHANED and not records()


def write(name, **data):
    directory = core.run_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(json.dumps(data))
    return directory / name


def test_dead_reused_foreign_and_broken_records_are_cleaned(sleeper):
    start = core.proc_stat(sleeper.pid)[2]
    gone = subprocess.Popen(["true"])  # pylint: disable=consider-using-with
    gone.wait()
    live = write("live.json", pid=sleeper.pid, start=start, host=core.HOST, label="a")
    dead = write("dead.json", pid=gone.pid, start="1", host=core.HOST)
    reused = write("reused.json", pid=sleeper.pid, start="1", host=core.HOST)
    fresh = write("fresh.json", pid=1, host="elsewhere/x", beat=core.wall(), heartbeat_s=60)
    stale = write("stale.json", pid=1, host="elsewhere/x", beat=core.wall() - 300, heartbeat_s=60)
    broken = write("broken.json")
    broken.write_text("{")
    tmp = write(f".x.json.{gone.pid}.tmp")
    kept = write(f".y.json.{os.getpid()}.tmp")
    assert {d.get("label") for d in records()} == {"a", None}
    assert live.exists() and fresh.exists() and kept.exists()
    for path in (dead, reused, stale, broken, tmp):
        assert not path.exists()
    assert not core.records(core.run_dir() / "missing")


def test_claim_refuses_a_live_holder_and_takes_over_a_dead_one(sleeper):
    record = core.Record("pid", "9", {"label": "pid 9"})
    record.data.update(pid=sleeper.pid, start=core.proc_stat(sleeper.pid)[2])
    record.claim()
    mine = core.Record("pid", "9", {})
    with pytest.raises(core.AlreadyWatched) as held:
        mine.claim()
    assert held.value.args[0]["pid"] == sleeper.pid
    assert f"pid {sleeper.pid}, running 0s" in core.holder_text(held.value.args[0])
    sleeper.kill()
    sleeper.wait()
    mine.claim()
    mine.beat("now")
    assert json.loads(mine.path.read_text())["state"] == "now"
    record.release()
    assert mine.path.exists()
    mine.release()
    assert not mine.path.exists()


def test_guard_gives_up_on_a_stuck_lock(tmp_path):
    (tmp_path / ".guard").touch()
    with open(tmp_path / ".guard", "r+", encoding="utf-8") as stuck:
        fcntl.flock(stuck, fcntl.LOCK_EX)
        start = time.monotonic()
        with core.Guard(tmp_path, patience=0.2):
            assert time.monotonic() - start >= 0.2


def test_holder_on_another_host():
    text = core.holder_text({"pid": 4, "host": "box/1", "started": core.wall(), "beat": 0})
    assert text.startswith("pid 4 on box, running")


def test_list_shows_live_watchers(sleeper, capsys):
    assert agent_wait.main(["list"]) == 0
    assert capsys.readouterr().out == "no live watchers\n"
    start = core.proc_stat(sleeper.pid)[2]
    now = core.wall()
    write(
        "a.json",
        pid=sleeper.pid,
        start=start,
        host=core.HOST,
        label="pr#48",
        started=now - 840,
        beat=now - 20,
        state="waiting on e2e",
    )
    write("b.json", pid=7, host="box/1", label="run 5", started=now, beat=now, heartbeat_s=60)
    assert agent_wait.main(["list"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["PID", "AGE", "BEAT", "WATCHER", "STATE"]
    assert out[1].split() == [str(sleeper.pid), "14m", "20s", "pr#48", "waiting", "on", "e2e"]
    assert "run 5 @box" in out[2]
    assert agent_wait.main(["list", "--json"]) == 0
    assert {d["label"] for d in json.loads(capsys.readouterr().out)} == {"pr#48", "run 5"}


def test_stop_ends_a_watcher_by_its_target(sleeper, capsys):
    argv = [sys.executable, AGENT_WAIT, "pid", str(sleeper.pid), "--interval", "0.2"]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, env=env()) as watcher:
        wait_for(records)
        assert agent_wait.main(["stop", "pr", "48"]) == core.ERROR
        assert agent_wait.main(["stop", "pid", str(sleeper.pid)]) == 0
        assert watcher.wait(timeout=10) == core.STOPPED
        assert "agent-wait: STOPPED: " in watcher.stdout.read()
    assert f"stopped pid {sleeper.pid} (pid {watcher.pid})" in capsys.readouterr().out
    assert not records()


def test_stop_by_pid_kills_a_watcher_that_ignores_term(capsys):
    with subprocess.Popen(["bash", "-c", "trap '' TERM; sleep 60"]) as stubborn:
        time.sleep(0.2)
        write(
            "s.json",
            pid=stubborn.pid,
            start=core.proc_stat(stubborn.pid)[2],
            host=core.HOST,
            label="cmd x",
        )
        assert agent_wait.main(["stop", str(stubborn.pid), "--grace", "0.2"]) == 0
        assert stubborn.wait(timeout=10) == -signal.SIGKILL
    assert "stopped cmd x" in capsys.readouterr().out


def test_stop_refuses_another_hosts_watcher(capsys):
    write("o.json", pid=7, host="box/1", label="run 5", beat=core.wall(), heartbeat_s=60)
    assert agent_wait.main(["stop", "run 5"]) == core.ERROR
    assert "runs on box/1; stop it there" in capsys.readouterr().out


def test_terminate_and_already_gone():
    assert core.terminate(999999999)
    with subprocess.Popen(["sleep", "60"]) as proc:
        assert core.terminate(proc.pid, core.proc_stat(proc.pid)[2], grace=5)
        proc.wait()


def test_session_in_process(monkeypatch):
    session = core.Session()
    try:
        assert not session.detached and session.orphaned() is None
        session.on_death_signal()
        parent = os.getppid()
        monkeypatch.setattr(os, "getppid", lambda: parent + 1)
        assert session.orphaned() == f"its parent (pid {parent}) exited"
        with pytest.raises(core.Interrupted) as stop:
            session.on_death_signal()
        assert stop.value.verdict.code == core.ORPHANED
    finally:
        core.set_death_signal(0)
        signal.signal(core.DEATH_SIGNAL, signal.SIG_DFL)


def test_detached_and_anchor(monkeypatch):
    assert core.anchor(os.getpid())[0] == os.getpid()
    assert core.anchor(1) is None
    assert core.anchor(999999999) is None
    real = signal.getsignal
    monkeypatch.setattr(
        signal, "getsignal", lambda s: signal.SIG_IGN if s == signal.SIGHUP else real(s)
    )
    assert core.detached()
    session = core.Session()
    assert session.detached
    session.anchor = (999999999, None)
    assert session.orphaned() == "its session (pid 999999999) exited"


def test_watcher_exits_orphaned_when_its_parent_dies(sleeper):
    out = subprocess.run(
        [sys.executable, "-c", SUBREAPER, PARENT, AGENT_WAIT, str(sleeper.pid)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env(),
        check=True,
    ).stdout
    assert out.strip().splitlines()[-1] == str(core.ORPHANED)
    assert not records()


def test_watcher_exits_orphaned_when_its_session_dies_under_a_live_shell(sleeper, tmp_path):
    result = tmp_path / "exit"
    subprocess.run(
        [sys.executable, "-c", SUBREAPER, SESSION, AGENT_WAIT, str(sleeper.pid), str(result)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env(),
        check=False,
    )
    wait_for(lambda: result.exists() and result.read_text().strip())
    assert result.read_text().strip() == f"exit={core.ORPHANED}"


def test_bash_tool_shape_keeps_running_until_its_target_exits(sleeper):
    script = f"cd / && true && {sys.executable} {AGENT_WAIT} pid {sleeper.pid} --interval 0.2"
    with subprocess.Popen(
        ["bash", "-c", script], stdout=subprocess.PIPE, text=True, env=env()
    ) as shell:
        wait_for(records)
        time.sleep(1)
        assert shell.poll() is None and records()
        sleeper.kill()
        sleeper.wait()
        assert shell.wait(timeout=10) == 0
        assert f"agent-wait: EXITED: pid {sleeper.pid}" in shell.stdout.read()


def test_detached_watcher_outlives_its_shell(sleeper, tmp_path):
    log = tmp_path / "out"
    script = f"{sys.executable} {AGENT_WAIT} pid {sleeper.pid} --interval 0.2 > {log} 2>&1 &"
    subprocess.run(["bash", "-c", script], check=True, timeout=10, env=env())
    wait_for(records)
    time.sleep(1)
    assert records()
    sleeper.kill()
    sleeper.wait()
    wait_for(lambda: "EXITED" in log.read_text())
    wait_for(lambda: not records())
