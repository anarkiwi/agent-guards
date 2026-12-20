#!/usr/bin/python3
"""The polling core every agent-wait kind shares: exit codes, the on-disk watcher records
that keep one watcher per target, heartbeat progress, orphan detection and the poll loop.
A kind supplies a check() returning a Seen; the engine does the rest."""

import ctypes
import fcntl
import json
import os
import re
import signal
import socket
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

OK = 0
ERROR = 1
FAILED = 2
CONFLICT = 3
BEHIND = 4
BLOCKED = 5
CLOSED = 6
TIMEOUT = 7
ALREADY_WATCHING = 8
STALLED = 9
ORPHANED = 10
CMD_TIMEOUT = 124
NOT_FOUND = 127
STOPPED = 128 + signal.SIGTERM

HEARTBEAT = 60
TRANSIENT_LIMIT = 10
STOP_GRACE = 10
PR_SET_PDEATHSIG = 1
DEATH_SIGNAL = signal.SIGUSR2
SHELLS = frozenset(
    {
        "bash",
        "sh",
        "dash",
        "zsh",
        "env",
        "timeout",
        "nohup",
        "setsid",
        "nice",
        "ionice",
        "stdbuf",
        "sudo",
        "flock",
        "time",
        "xargs",
        "agent-wait",
        "pr-wait",
    }
)

clock = time.monotonic
wall = time.time
sleep = time.sleep


@dataclass
class Verdict:
    """How a wait ended: the exit code, the OUTCOME word and what to do next."""

    code: int
    outcome: str
    advice: str


@dataclass
class Seen:
    """One poll's observation. key is the stable summary whose change prints a line at
    once; text is the printed line, which may carry durations; verdict ends the wait."""

    key: str
    text: str = ""
    verdict: Verdict = None

    def __post_init__(self):
        self.text = self.text or self.key


class Transient(Exception):
    """A failed poll worth retrying: the network, a timeout, a 5xx or a rate limit."""


class Interrupted(Exception):
    """The wait was ended from outside: its parent or session died, or it was stopped."""

    def __init__(self, verdict):
        super().__init__(verdict.outcome)
        self.verdict = verdict


class AlreadyWatched(Exception):
    """Another live watcher holds the target; args[0] is its record."""


def duration(seconds):
    """Compact duration: 45s, 11m, 2h05m."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def proc_stat(pid):
    """(state letter, parent pid, start time in ticks) of a process, else None once gone."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            fields = handle.read().rpartition(")")[2].split()
    except (OSError, ValueError):
        return None
    return fields[0], int(fields[1]), fields[19]


def alive(pid, start=None):
    """Whether pid runs (not a zombie) and, given start, is the same process that did."""
    stat = proc_stat(pid) if pid and pid > 0 else None
    return stat is not None and stat[0] not in ("Z", "X") and start in (None, stat[2])


def read_line(path):
    """A small file's stripped text, empty when it cannot be read."""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def comm(pid):
    return read_line(f"/proc/{pid}/comm")


HOST = f"{socket.gethostname()}/{read_line('/proc/sys/kernel/random/boot_id')}"


def run_dir():
    """Where watcher records live: $XDG_RUNTIME_DIR/agent-wait, else /tmp/agent-wait."""
    return Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / "agent-wait"


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name)[:120]


class Guard:
    """A short exclusive flock over the record directory while records are judged and
    written; best effort, so a lock a dead NFS client left cannot block a watcher."""

    def __init__(self, directory, patience=5.0):
        self.path = Path(directory) / ".guard"
        self.patience = patience
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a", encoding="utf-8")  # pylint: disable=consider-using-with
        deadline = time.monotonic() + self.patience
        while True:
            try:
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.05)

    def __exit__(self, *exc):
        self.handle.close()


def read_record(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_record(path, data):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def live(data):
    """Whether a record's watcher still runs: on this host by pid and start time, on
    another host (a shared /tmp) by a heartbeat no older than three beats and a minute."""
    if data.get("host") == HOST:
        return alive(data.get("pid"), data.get("start"))
    beat = float(data.get("heartbeat_s") or HEARTBEAT)
    return wall() - float(data.get("beat") or 0) <= 3 * beat + 60


def records(directory=None):
    """[(path, record)] of every live watcher, removing the records of dead ones."""
    directory = Path(directory or run_dir())
    if not directory.is_dir():
        return []
    found = []
    with Guard(directory):
        for path in sorted(directory.glob("*.json")):
            data = read_record(path)
            if data is not None and live(data):
                found.append((path, data))
            else:
                path.unlink(missing_ok=True)
        for tmp in directory.glob(".*.tmp"):
            pid = tmp.name.rsplit(".", 2)[-2]
            if not (pid.isdigit() and alive(int(pid))):
                tmp.unlink(missing_ok=True)
    return found


class Record:
    """This watcher's record: claimed for one target, refreshed on each printed line."""

    def __init__(self, kind, key, fields):
        self.path = run_dir() / f"{safe(f'{kind}-{key}')}.json"
        now = wall()
        stat = proc_stat(os.getpid())
        self.data = {
            "pid": os.getpid(),
            "start": stat[2] if stat else None,
            "host": HOST,
            "kind": kind,
            "key": key,
            "cwd": os.getcwd(),
            "command": sys.argv,
            "started": now,
            "beat": now,
            "state": "starting",
            **fields,
        }

    def claim(self):
        """Write the record, or raise AlreadyWatched with the live holder's record."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with Guard(self.path.parent):
            held = read_record(self.path)
            if held is not None and held.get("pid") != os.getpid() and live(held):
                raise AlreadyWatched(held)
            write_record(self.path, self.data)
        return self

    def beat(self, state):
        self.data.update(beat=wall(), state=state)
        try:
            write_record(self.path, self.data)
        except OSError:
            pass

    def release(self):
        held = read_record(self.path)
        if held is not None and held.get("pid") == self.data["pid"] and held.get("host") == HOST:
            self.path.unlink(missing_ok=True)


def holder_text(held):
    """'pid 123, running 14m, last beat 20s ago' for a record."""
    now = wall()
    where = "" if held.get("host") == HOST else f" on {held.get('host', '?').split('/')[0]}"
    return (
        f"pid {held.get('pid')}{where}, running {duration(now - held.get('started', now))}, "
        f"last beat {duration(now - held.get('beat', now))} ago"
    )


def detached():
    """Whether this process was started to outlive its shell: under nohup (SIGHUP
    ignored), with `&` from a non-interactive shell (SIGINT ignored), or under setsid."""
    return (
        signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
        or signal.getsignal(signal.SIGINT) == signal.SIG_IGN
        or os.getsid(0) == os.getpid()
    )


def anchor(pid):
    """(pid, start) of the nearest process at or above pid that is not a shell or a
    wrapper -- the agent session -- else None when that is init."""
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        stat = proc_stat(pid)
        if stat is None:
            return None
        if comm(pid) not in SHELLS:
            return pid, stat[2]
        pid = stat[1]
    return None


def set_death_signal(sig):
    """Ask the kernel to send sig when the parent exits (Linux prctl); False if unavailable."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_PDEATHSIG, int(sig), 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


class Session:
    """Watches the process that started this watcher and the agent session above it, so a
    watcher never outlives them. A watcher started detached (nohup, `&`, setsid) only
    watches the session."""

    def __init__(self):
        self.parent = os.getppid()
        self.detached = detached() or self.parent == 1
        stat = proc_stat(self.parent)
        self.parent_start = stat[2] if stat else None
        self.anchor = anchor(self.parent)
        if not self.detached:
            signal.signal(DEATH_SIGNAL, self.on_death_signal)
            set_death_signal(DEATH_SIGNAL)

    def orphaned(self):
        """Why this watcher is orphaned, else None."""
        if not self.detached and (
            os.getppid() != self.parent or not alive(self.parent, self.parent_start)
        ):
            return f"its parent (pid {self.parent}) exited"
        if self.anchor and not alive(*self.anchor):
            return f"its session (pid {self.anchor[0]}) exited"
        return None

    def check(self):
        why = self.orphaned()
        if why:
            raise Interrupted(Verdict(ORPHANED, "ORPHANED", f"{why}; nothing waits for this"))

    def on_death_signal(self, *_):
        self.check()


class Progress:
    """Prints `[HH:MM +age] label text` on stderr when the state changes and at least every
    heartbeat seconds, and refreshes the watcher's record with it."""

    def __init__(self, label, heartbeat=HEARTBEAT, record=None):
        self.label = label
        self.heartbeat = heartbeat
        self.record = record
        self.start = clock()
        self.polls = 0
        self.key = None
        self.text = ""
        self.printed = None

    def age(self):
        return clock() - self.start

    def line(self, text):
        stamp = time.strftime("%H:%M", time.localtime(wall()))
        print(f"[{stamp} +{duration(self.age())}] {self.label} {text}", file=sys.stderr, flush=True)

    def update(self, seen):
        self.polls += 1
        self.text = seen.text
        now = clock()
        if seen.key != self.key or self.printed is None or now - self.printed >= self.heartbeat:
            self.line(seen.text)
            self.key, self.printed = seen.key, now
            if self.record is not None:
                self.record.beat(seen.text)


def gaps(interval, factor=1.0, ceiling=None):
    """Seconds between polls: interval, growing by factor up to ceiling."""
    while True:
        yield interval
        interval = min(interval * factor, ceiling or interval * factor)


@dataclass
class Watch:
    """One wait: kind and key name the target in the record, label prefixes progress,
    target is named in the final line."""

    kind: str
    key: str
    label: str
    target: str
    timeout: float = 3600
    heartbeat: float = HEARTBEAT
    fields: dict = field(default_factory=dict)
    progress: Progress = None
    session: Session = None

    def poll(self, check, intervals, nap=None):
        """Call check() -> Seen until a verdict, napping between calls (nap may return
        early); a Transient is retried up to TRANSIENT_LIMIT times in a row."""
        nap = nap or sleep
        failures = 0
        for gap in intervals:
            if self.session is not None:
                self.session.check()
            try:
                seen = check()
                failures = 0
            except Transient as err:
                failures += 1
                if failures >= TRANSIENT_LIMIT:
                    return Verdict(ERROR, "ERROR", f"{failures} failed polls in a row: {err}")
                seen = Seen(f"failed: {err}", f"poll failed ({failures}/{TRANSIENT_LIMIT}): {err}")
            self.progress.update(seen)
            if seen.verdict is not None:
                return seen.verdict
            left = self.timeout - self.progress.age()
            if left <= 0:
                return Verdict(
                    TIMEOUT,
                    "TIMEOUT",
                    f"gave up after {duration(self.progress.age())}; last {seen.text}",
                )
            nap(max(0.0, min(gap, left, self.heartbeat)))
        return None

    def run(self, check, intervals, nap=None, orphan=True):
        """Claim the target, poll, and release it; return the Verdict."""
        record = Record(
            self.kind,
            self.key,
            {
                "label": self.label,
                "target": self.target,
                "heartbeat_s": self.heartbeat,
                **self.fields,
            },
        )
        try:
            record.claim()
        except AlreadyWatched as held:
            return Verdict(
                ALREADY_WATCHING,
                "ALREADY_WATCHING",
                f"another watcher ({holder_text(held.args[0])}) waits for it; act on its exit "
                "instead of starting a second",
            )
        self.progress = Progress(self.label, self.heartbeat, record)
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
        try:
            for sig, handler in previous.items():
                if handler != signal.SIG_IGN:
                    signal.signal(sig, stopped)
            if orphan:
                self.session = Session()
            return self.poll(check, intervals, nap)
        except Interrupted as stop:
            return stop.verdict
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            if self.session is not None and not self.session.detached:
                set_death_signal(0)
                signal.signal(DEATH_SIGNAL, signal.SIG_DFL)
            record.release()


def stopped(signum, _frame):
    raise Interrupted(
        Verdict(STOPPED, "STOPPED", f"stopped by {signal.Signals(signum).name}; start it again")
    )


def finish(prog, verdict, target):
    """Print the final line and return the exit code."""
    print(f"{prog}: {verdict.outcome}: {target}: {verdict.advice}", flush=True)
    return verdict.code


def terminate(pid, start=None, grace=STOP_GRACE):
    """SIGTERM pid, then SIGKILL after grace seconds; True once it has exited."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        if not alive(pid, start):
            return True
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        deadline = time.monotonic() + wait
        while alive(pid, start) and time.monotonic() < deadline:
            time.sleep(0.05)
    return not alive(pid, start)
