"""Shared fixtures: the guards modules on the path as installed, an isolated record directory,
a scripted fake `gh` on PATH and a fake clock for the polling core."""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent / "guards"))

import watch_core  # pylint: disable=wrong-import-position

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
state = os.environ["FAKE_GH"]
argv = sys.argv[1:]
with open(os.path.join(state, "calls.jsonl"), "a") as log:
    log.write(json.dumps(argv) + "\\n")
with open(os.path.join(state, "script.json")) as handle:
    rules = json.load(handle)
counts_path = os.path.join(state, "counts.json")
counts = json.load(open(counts_path)) if os.path.exists(counts_path) else {}
words = [a for i, a in enumerate(argv) if not a.startswith("-") and argv[i - 1] != "-H"]
for i, rule in enumerate(rules):
    if "api" in rule:
        hit = argv[:1] == ["api"] and words[-1:] == [rule["api"]]
    else:
        hit = argv[: len(rule["match"])] == rule["match"]
    if not hit:
        continue
    n = counts.get(str(i), 0)
    counts[str(i)] = n + 1
    json.dump(counts, open(counts_path, "w"))
    reply = rule["replies"][min(n, len(rule["replies"]) - 1)]
    out = reply.get("json")
    body = json.dumps(out) if out is not None else reply.get("stdout", "")
    if "api" in rule:
        status = reply.get("status", 200)
        etag = reply.get("etag")
        if etag and ("If-None-Match: " + etag) in argv:
            status, body = 304, ""
        head = "HTTP/2.0 %d X\\n" % status + ("Etag: %s\\n" % etag if etag else "")
        for name, value in reply.get("headers", {}).items():
            head += "%s: %s\\n" % (name, value)
        if status:
            sys.stdout.write(head + "\\n" + body if "-i" in argv else body)
        sys.stderr.write(reply.get("stderr", "" if status < 300 else "gh: HTTP %d" % status))
        sys.exit(reply.get("rc", 0 if status < 300 else 1))
    sys.stdout.write(body)
    sys.stderr.write(reply.get("stderr", ""))
    sys.exit(reply.get("rc", 0))
sys.stderr.write("fake gh: no rule for %r" % argv)
sys.exit(1)
"""


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MERGE_DIR", str(tmp_path / "merge"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    for name in ("CLAUDE_PROJECT_DIR", "AGENT_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(name="bindir")
def bindir_fixture(tmp_path, monkeypatch):
    path = tmp_path / "bin"
    path.mkdir()
    monkeypatch.setenv("PATH", f"{path}{os.pathsep}{os.environ['PATH']}")
    return path


class FakeGh:
    """gh on PATH answering scripted replies, in order and repeating the last: `api` rules
    by path, with HTTP status, ETag (a matching If-None-Match gets a 304) and headers;
    other rules by argv prefix."""

    def __init__(self, bindir, state):
        self.state = state
        state.mkdir()
        (bindir / "gh").write_text(FAKE_GH)
        (bindir / "gh").chmod(0o755)

    def script(self, *rules):
        data = []
        for match, replies in rules:
            key = "api" if isinstance(match, str) else "match"
            data.append({key: match, "replies": replies})
        (self.state / "script.json").write_text(json.dumps(data))
        (self.state / "counts.json").unlink(missing_ok=True)
        (self.state / "calls.jsonl").unlink(missing_ok=True)

    def calls(self):
        path = self.state / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def api_calls(self, path):
        return [c for c in self.calls() if c[:1] == ["api"] and c[-1] == path]


@pytest.fixture(name="gh")
def gh_fixture(bindir, tmp_path, monkeypatch):
    fake = FakeGh(bindir, tmp_path / "gh")
    monkeypatch.setenv("FAKE_GH", str(fake.state))
    return fake


class Clock:
    """Monotonic and wall time that only move when the core sleeps or a test says so."""

    def __init__(self):
        self.now = 1000.0
        self.wall = 1_800_000_000.0
        self.naps = []

    def advance(self, seconds):
        self.now += seconds
        self.wall += seconds

    def sleep(self, seconds):
        self.naps.append(seconds)
        self.advance(seconds)


@pytest.fixture(name="clock")
def clock_fixture(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(watch_core, "clock", lambda: fake.now)
    monkeypatch.setattr(watch_core, "wall", lambda: fake.wall)
    monkeypatch.setattr(watch_core, "sleep", fake.sleep)
    return fake
