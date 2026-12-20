"""Tests for agent-wait: a fake gh on PATH, a local HTTP registry and real processes."""

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import waiters
import agent_wait

URL = "https://github.com/acme/widget/pull/7"
RUN_URL = "https://github.com/acme/widget/actions/runs/5"
SHA = "c" * 40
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
for i, rule in enumerate(rules):
    if argv[: len(rule["match"])] == rule["match"]:
        n = counts.get(str(i), 0)
        counts[str(i)] = n + 1
        json.dump(counts, open(counts_path, "w"))
        reply = rule["replies"][min(n, len(rule["replies"]) - 1)]
        out = reply.get("json")
        sys.stdout.write(json.dumps(out) if out is not None else reply.get("stdout", ""))
        sys.stderr.write(reply.get("stderr", ""))
        sys.exit(reply.get("rc", 0))
sys.stderr.write("fake gh: no rule for %r" % argv)
sys.exit(1)
"""


def pr(**overrides):
    status = {
        "number": 7,
        "url": URL,
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": SHA,
        "statusCheckRollup": [
            {"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    }
    status.update(overrides)
    return status


def ok(value):
    return {"json": value}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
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
    """gh on PATH answering scripted replies per argv prefix, in order, repeating the last."""

    def __init__(self, bindir, state):
        self.state = state
        state.mkdir()
        (bindir / "gh").write_text(FAKE_GH)
        (bindir / "gh").chmod(0o755)
        os.environ["FAKE_GH"] = str(state)

    def script(self, *rules):
        data = [{"match": match, "replies": replies} for match, replies in rules]
        (self.state / "script.json").write_text(json.dumps(data))
        (self.state / "counts.json").unlink(missing_ok=True)

    def calls(self):
        path = self.state / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture(name="gh")
def gh_fixture(bindir, tmp_path, monkeypatch):
    fake = FakeGh(bindir, tmp_path / "gh")
    monkeypatch.setenv("FAKE_GH", str(fake.state))
    return fake


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(cwd, name, text, message):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)


@pytest.fixture(name="checkout")
def checkout_fixture(tmp_path):
    """A main checkout of github.com/acme/widget whose branch feat sits in a linked worktree
    and has been squash-merged upstream."""
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(bare))
    main = tmp_path / "widget"
    git(tmp_path, "clone", "-q", str(bare), str(main))
    commit(main, "a.txt", "a\n", "root")
    git(main, "push", "-q", "origin", "main")
    tree = main / ".claude" / "worktrees" / "feat"
    git(main, "worktree", "add", "-q", str(tree), "-b", "feat")
    commit(tree, "b.txt", "b\n", "feature")
    git(tree, "push", "-q", "origin", "feat")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(bare), str(other))
    git(other, "merge", "-q", "--squash", "origin/feat")
    git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "feature (#7)")
    git(other, "push", "-q", "origin", "main")
    git(main, "config", "remote.origin.url", "https://github.com/acme/widget.git")
    git(main, "config", "url." + str(bare) + ".insteadOf", "https://github.com/acme/widget.git")
    return main, tree


def test_pr_merge_prunes_the_merged_branch(gh, checkout, monkeypatch, capsys):
    main, tree = checkout
    merged = pr(state="MERGED")
    gh.script(
        (
            ["pr", "view", "7", "--json", "headRefName,state,url"],
            [ok({"headRefName": "feat", "state": "MERGED", "url": URL})],
        ),
        (["pr", "view"], [ok(pr()), ok(merged)]),
        (["pr", "merge"], [{"rc": 0}]),
    )
    monkeypatch.chdir(main)
    assert agent_wait.main(["pr", "7", "--merge", "--interval", "0"]) == agent_wait.OK
    out = capsys.readouterr().out
    assert "pr-wait: MERGED" in out
    assert "agent-wait: cleanup: feat: removed" in out
    assert not tree.exists()
    assert "feat" not in git(main, "branch", "--list")
    assert git(main, "rev-parse", "main") == git(main, "rev-parse", "origin/main")
    merge = [c for c in gh.calls() if c[:2] == ["pr", "merge"]][0]
    assert "--match-head-commit" in merge and SHA in merge


def test_pr_cleanup_skips_another_repos_checkout(gh, checkout, monkeypatch, capsys):
    main, tree = checkout
    git(main, "config", "remote.origin.url", "https://github.com/acme/other.git")
    gh.script(
        (
            ["pr", "view", "7", "--json", "headRefName,state,url"],
            [ok({"headRefName": "feat", "state": "MERGED", "url": URL})],
        ),
        (["pr", "view"], [ok(pr(state="MERGED"))]),
    )
    monkeypatch.chdir(main)
    assert agent_wait.main(["pr", "7", "--merge"]) == agent_wait.OK
    assert "is not a checkout of acme/widget: nothing cleaned" in capsys.readouterr().out
    assert tree.exists()


def test_pr_cleanup_reports_gh_failure_and_unmerged(gh, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    gh.script(
        (["pr", "view", "7", "--json", "headRefName,state,url"], [{"rc": 1, "stderr": "boom"}]),
        (["pr", "view"], [ok(pr(state="MERGED"))]),
    )
    assert agent_wait.main(["pr", "7", "--merge"]) == agent_wait.OK
    assert "cleanup: skipped: boom" in capsys.readouterr().out
    gh.script(
        (["pr", "view", "7", "--json", "headRefName,state,url"], [ok({"state": "OPEN"})]),
        (["pr", "view"], [ok(pr(state="MERGED"))]),
    )
    assert agent_wait.main(["pr", "7", "--merge"]) == agent_wait.OK
    assert "PR not merged: nothing to clean up" in capsys.readouterr().out


def test_pr_outcomes_pass_through_without_cleanup(gh, capsys):
    gh.script((["pr", "view"], [ok(pr(mergeable="CONFLICTING"))]))
    assert agent_wait.main(["pr", "7", "--merge"]) == 3
    gh.script((["pr", "view"], [ok(pr())]))
    assert agent_wait.main(["pr", "7", "-R", "acme/widget"]) == agent_wait.OK
    out = capsys.readouterr().out
    assert "cleanup" not in out and "pr-wait: READY" in out
    assert ["pr", "view", "7", "-R", "acme/widget", "--json"] == gh.calls()[-1][:6]


def run_view(status, conclusion="", jobs=None):
    return ok(
        {
            "databaseId": 5,
            "status": status,
            "conclusion": conclusion,
            "url": RUN_URL,
            "jobs": jobs or [{"name": "build", "status": status, "conclusion": conclusion}],
        }
    )


@pytest.mark.parametrize(
    "conclusion,code,outcome",
    [
        ("success", agent_wait.OK, "SUCCESS"),
        ("skipped", agent_wait.OK, "SUCCESS"),
        ("failure", agent_wait.FAILED, "FAILED: " + RUN_URL + ": failure: build"),
        ("cancelled", agent_wait.CANCELLED, "CANCELLED"),
    ],
)
def test_run_by_id(gh, capsys, conclusion, code, outcome):
    gh.script(
        (
            ["run", "view", "5"],
            [run_view("queued"), run_view("in_progress"), run_view("completed", conclusion)],
        ),
    )
    assert agent_wait.main(["run", "5", "--interval", "0.01"]) == code
    captured = capsys.readouterr()
    assert outcome in captured.out
    assert "#1 status=queued jobs 0/1" in captured.err
    assert "#3 status=completed jobs 1/1" in captured.err


def test_run_for_a_branch_finds_the_run_of_its_head(gh, capsys):
    gh.script(
        (["api", "repos/acme/widget/commits/main"], [{"stdout": SHA + "\n"}]),
        (["run", "list"], [ok([]), ok([{"databaseId": 5}])]),
        (["run", "view", "5"], [run_view("completed", "success")]),
    )
    argv = ["run", "release.yml@main", "-R", "acme/widget", "--interval", "0.01"]
    assert agent_wait.main(argv) == agent_wait.OK
    listing = [c for c in gh.calls() if c[:2] == ["run", "list"]][0]
    assert listing[listing.index("--commit") + 1] == SHA
    assert listing[listing.index("--workflow") + 1] == "release.yml"
    assert "-R" in listing
    assert "no release.yml run for cccccccccccc yet" in capsys.readouterr().err


def test_run_for_a_sha_needs_no_lookup(gh):
    gh.script(
        (["run", "list"], [ok([{"databaseId": 5}])]),
        (["run", "view", "5"], [run_view("completed", "success")]),
    )
    assert agent_wait.main(["run", f"ci.yml@{SHA}"]) == agent_wait.OK
    assert not [c for c in gh.calls() if c[0] == "api"]
    assert "-R" not in gh.calls()[0]


def test_run_errors_and_timeouts(gh, capsys):
    gh.script((["api"], [{"rc": 1, "stderr": "no such ref"}]))
    assert agent_wait.main(["run", "ci.yml@nope"]) == agent_wait.ERROR
    assert "no such ref" in capsys.readouterr().err
    assert agent_wait.main(["run", "no-ref"]) == agent_wait.ERROR
    gh.script((["run", "list"], [ok([])]))
    assert agent_wait.main(["run", f"ci.yml@{SHA}", "--settle", "0.05", "--interval", "0.01"]) == 7
    assert "no run appeared" in capsys.readouterr().out
    gh.script((["run", "view", "5"], [run_view("in_progress")]))
    assert agent_wait.main(["run", "5", "--timeout", "0.05", "--interval", "0.01"]) == 7
    assert "TIMEOUT: " + RUN_URL in capsys.readouterr().out


def test_run_already_watched(gh, capsys):
    gh.script((["run", "view", "5"], [run_view("in_progress")]))
    held = agent_wait.lock("run", "acme/widget-5")
    with held:
        assert agent_wait.main(["run", "5"]) == agent_wait.ALREADY_WATCHING
    assert f"(pid {os.getpid()})" in capsys.readouterr().out


class Registry(BaseHTTPRequestHandler):
    """Serves scripted (status, body) replies per path, in order, repeating the last."""

    routes = {}
    seen = []

    def do_GET(self):  # pylint: disable=invalid-name
        Registry.seen.append((self.path, dict(self.headers)))
        replies = Registry.routes.get(self.path) or Registry.routes.get(self.path.split("?")[0])
        if not replies:
            status, body = 404, b""
        else:
            status, body = replies.pop(0) if len(replies) > 1 else replies[0]
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

    def log_message(self, *args):  # pylint: disable=arguments-differ
        del args


@pytest.fixture(name="registry")
def registry_fixture(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Registry)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    for env, _ in agent_wait.REGISTRIES.values():
        monkeypatch.setenv(env, url)
    Registry.routes, Registry.seen = {}, []
    yield Registry
    server.shutdown()


def simple(*names):
    return {"files": [{"filename": name} for name in names]}


def test_pypi_waits_for_the_json_api_and_the_index(registry, capsys):
    registry.routes = {
        "/pypi/Foo.Bar/1.0/json": [(404, b""), (200, {})],
        "/simple/foo-bar/": [
            (200, simple("foo_bar-0.9.tar.gz")),
            (200, simple("Foo.Bar-1.0.tar.gz")),
        ],
    }
    argv = ["pkg", "pypi", "Foo.Bar==1.0", "--interval", "0.01"]
    assert agent_wait.main(argv) == agent_wait.OK
    captured = capsys.readouterr()
    assert "PUBLISHED: pypi:Foo.Bar==1.0" in captured.out
    for state in ("json=404", "json=200 simple=missing", "json=200 simple=listed"):
        assert state in captured.err
    accept = [h.get("Accept") for p, h in registry.seen if p.startswith("/simple/")]
    assert accept[0] == "application/vnd.pypi.simple.v1+json"


def test_pypi_simple_index_errors_and_timeout(registry, capsys):
    registry.routes = {"/pypi/x/1/json": [(200, {})], "/simple/x/": [(503, b"")]}
    assert agent_wait.main(["pkg", "pypi", "x==1", "--timeout", "0.05", "--interval", "0.01"]) == 7
    assert "last json=200 simple=503" in capsys.readouterr().out


@pytest.mark.parametrize(
    "filename,listed",
    [
        ("foo_bar-1.0-py3-none-any.whl", True),
        ("foo-bar-1.0.tar.gz", True),
        ("foo_bar-1.0.1.tar.gz", False),
        ("foo_baz-1.0.tar.gz", False),
    ],
)
def test_index_filenames(filename, listed):
    assert agent_wait.lists(filename, "Foo-Bar", "1.0") is listed


def test_npm_scoped_package(registry):
    registry.routes = {
        "/@acme%2Fwidget": [
            (404, b""),
            (200, {"versions": {"0.9.0": {}}}),
            (200, {"versions": {"1.0.0": {}}}),
        ],
    }
    assert agent_wait.main(["pkg", "npm", "@acme/widget==1.0.0", "--interval", "0.01"]) == 0
    assert len(registry.seen) == 3


def test_ghcr_manifest_with_an_anonymous_token(registry):
    registry.routes = {
        "/token": [(200, {"token": "anon"})],
        "/v2/acme/widget/manifests/1.0": [(404, b""), (200, {})],
    }
    argv = ["pkg", "ghcr", "ghcr.io/Acme/widget:1.0", "--interval", "0.01"]
    assert agent_wait.main(argv) == agent_wait.OK
    manifests = [h for p, h in registry.seen if p.startswith("/v2/")]
    assert manifests[-1]["Authorization"] == "Bearer anon"
    assert "application/vnd.oci.image.index.v1+json" in manifests[-1]["Accept"]
    token = [p for p, _ in registry.seen if p.startswith("/token")][0]
    assert "scope=repository%3Aacme%2Fwidget%3Apull" in token


def test_ghcr_refused_token_falls_back_to_docker(registry, bindir, capsys):
    registry.routes = {"/token": [(401, b"")]}
    docker = bindir / "docker"
    docker.write_text('#!/bin/sh\necho "$@" >> "$(dirname "$0")/docker.log"\nexit 0\n')
    docker.chmod(0o755)
    assert agent_wait.main(["pkg", "ghcr", "acme/widget:1.0"]) == agent_wait.OK
    assert "manifest inspect 127.0.0.1:" in (bindir / "docker.log").read_text()
    assert "docker manifest found" in capsys.readouterr().err
    registry.routes = {
        "/token": [(200, {"token": "t"})],
        "/v2/acme/widget/manifests/1.0": [(403, b"")],
    }
    docker.write_text("#!/bin/sh\nexit 1\n")
    assert agent_wait.main(["pkg", "ghcr", "acme/widget:1.0", "--timeout", "0.02"]) == 7


def test_ghcr_without_docker_is_an_error(registry, monkeypatch, capsys):
    registry.routes = {"/token": [(403, b"")]}
    monkeypatch.setenv("PATH", "/nonexistent")
    assert agent_wait.main(["pkg", "ghcr", "acme/widget:1.0"]) == agent_wait.ERROR
    assert "docker manifest inspect" in capsys.readouterr().out


def test_ghcr_token_error_keeps_waiting(registry, capsys):
    registry.routes = {"/token": [(500, b"")]}
    assert agent_wait.main(["pkg", "ghcr", "a/b:1", "--timeout", "0.02"]) == agent_wait.TIMEOUT
    assert "token=500" in capsys.readouterr().err


def test_unreachable_registry_keeps_waiting(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_WAIT_PYPI", "http://127.0.0.1:9")
    assert agent_wait.main(["pkg", "pypi", "x==1", "--timeout", "0.02"]) == agent_wait.TIMEOUT
    assert "json=None" in capsys.readouterr().err


@pytest.mark.parametrize(
    "registry_name,spec",
    [("pypi", "x"), ("npm", "==1"), ("ghcr", "widget:1"), ("ghcr", "a/b"), ("ghcr", "a/b:")],
)
def test_bad_package_specs(registry_name, spec, capsys):
    assert agent_wait.main(["pkg", registry_name, spec]) == agent_wait.ERROR
    assert "expected" in capsys.readouterr().out


def test_pkg_already_watched(capsys):
    with agent_wait.lock("pkg", "pypi:x==1"):
        assert agent_wait.main(["pkg", "pypi", "x==1"]) == agent_wait.ALREADY_WATCHING
    assert "ALREADY_WATCHING" in capsys.readouterr().out


def test_pkg_backoff_grows_to_the_ceiling():
    gaps = agent_wait.gaps(10, 1.5, 20)
    assert [next(gaps) for _ in range(4)] == [10, 15, 20, 20]


def test_pid_waits_for_a_real_process(capsys):
    child = subprocess.Popen(["sleep", "0.3"])  # pylint: disable=consider-using-with
    start = time.monotonic()
    assert agent_wait.main(["pid", str(child.pid), "--interval", "5"]) == agent_wait.OK
    assert time.monotonic() - start < 3
    child.wait()
    captured = capsys.readouterr()
    assert f"EXITED: pid {child.pid}: exited after" in captured.out
    assert "#1 running" in captured.err


def test_pid_without_pidfd_polls(monkeypatch):
    def refuse(_pid):
        raise OSError("no pidfd")

    monkeypatch.setattr(os, "pidfd_open", refuse)
    child = subprocess.Popen(["sleep", "0.2"])  # pylint: disable=consider-using-with
    assert agent_wait.main(["pid", str(child.pid), "--interval", "0.05"]) == agent_wait.OK
    child.wait()


def test_pid_not_running_timeout_and_already_watched(capsys):
    gone = subprocess.Popen(["true"])  # pylint: disable=consider-using-with
    gone.wait()
    assert agent_wait.main(["pid", str(gone.pid)]) == agent_wait.OK
    assert "not running" in capsys.readouterr().out
    with subprocess.Popen(["sleep", "30"]) as child:
        try:
            argv = ["pid", str(child.pid), "--timeout", "0.1", "--interval", "0.05"]
            assert agent_wait.main(argv) == agent_wait.TIMEOUT
            start = agent_wait.proc_stat(child.pid)[1]
            with agent_wait.lock("pid", f"{child.pid}-{start}"):
                assert agent_wait.main(["pid", str(child.pid)]) == agent_wait.ALREADY_WATCHING
        finally:
            child.kill()


def test_cmd_keeps_the_whole_output_and_its_exit_code(tmp_path, capsys):
    log = tmp_path / "logs" / "build.log"
    script = "for i in $(seq 30); do echo out $i; done; echo err >&2; exit 3"
    argv = ["cmd", "--log", str(log), "--tail", "2", "--", "bash", "-c", script]
    assert agent_wait.main(argv) == 3
    text = log.read_text()
    assert "out 1\n" in text and "err\n" in text
    out = capsys.readouterr().out.splitlines()
    assert out == ["out 30", "err", f"agent-wait: EXIT 3: {log}: full output in the log"]


def test_cmd_timeout_kills_the_process_group(tmp_path, capsys):
    log = tmp_path / "x.log"
    script = "sleep 30 & echo $! > " + str(tmp_path / "grandchild") + "; wait"
    argv = ["cmd", "--log", str(log), "--timeout", "0.3", "--interval", "0.1"]
    assert agent_wait.main(argv + ["--", "bash", "-c", script]) == agent_wait.CMD_TIMEOUT
    grandchild = int((tmp_path / "grandchild").read_text())
    deadline = time.monotonic() + 5
    while agent_wait.alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not agent_wait.alive(grandchild)
    assert "TIMEOUT" in capsys.readouterr().out


def test_cmd_stop_escalates_to_kill(tmp_path):
    script = "trap '' TERM; echo ready; sleep 30"
    log = tmp_path / "trap.log"
    with open(log, "wb") as out:
        proc = subprocess.Popen(  # pylint: disable=consider-using-with
            ["bash", "-c", script], stdout=out, start_new_session=True
        )
        while b"ready" not in log.read_bytes():
            time.sleep(0.02)
        original = subprocess.Popen.wait

        def quick(self, timeout=None):
            return original(self, timeout=None if timeout is None else min(timeout, 0.2))

        subprocess.Popen.wait = quick
        try:
            agent_wait.stop(proc)
        finally:
            subprocess.Popen.wait = original
    assert proc.returncode == -9


def test_cmd_errors(tmp_path, capsys):
    log = tmp_path / "n.log"
    assert agent_wait.main(["cmd", "--log", str(log), "--", "no-such-command-x"]) == 127
    assert "NOT_RUN" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        agent_wait.main(["cmd", "--log", str(log)])
    key = __import__("hashlib").sha1(str(log.resolve()).encode()).hexdigest()[:16]
    with agent_wait.lock("cmd", key):
        assert agent_wait.main(["cmd", "--log", str(log), "--", "true"]) == 8


def repo(path, ignore=None):
    path.mkdir()
    git(path, "init", "-q")
    if ignore:
        (path / ".gitignore").write_text(ignore)
    return path


def test_cmd_default_log_location(tmp_path, monkeypatch):
    monkeypatch.chdir(repo(tmp_path / "ignored", "/build/\n"))
    log = agent_wait.default_log(["make", "x"])
    assert log.parent == tmp_path / "ignored" / "build" / "agent-wait"
    assert log.name.endswith("-make.log")
    monkeypatch.chdir(repo(tmp_path / "plain"))
    assert agent_wait.default_log(["x"]).parent == tmp_path / "plain" / ".git" / "agent-wait"
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "t"))
    assert agent_wait.default_log(["/bin/sh"]).parent == tmp_path / "t" / "agent-wait"


def test_cmd_default_log_runs_in_the_repo(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(repo(tmp_path / "r", "/build/\n"))
    assert agent_wait.main(["cmd", "--", "echo", "hi"]) == 0
    logs = list((tmp_path / "r" / "build" / "agent-wait").iterdir())
    assert len(logs) == 1 and logs[0].read_text() == "hi\n"
    assert git(tmp_path / "r", "status", "--porcelain") == "?? .gitignore"
    assert capsys.readouterr().out.startswith("hi\n")


def test_usage_and_unknown_kinds(capsys):
    assert agent_wait.main(["--help"]) == agent_wait.OK
    text = capsys.readouterr().out
    for waiter in waiters.load().waiters.values():
        assert waiter["usage"] in text
    assert agent_wait.main([]) == agent_wait.ERROR
    assert agent_wait.main(["nap"]) == agent_wait.ERROR
    assert "unknown kind 'nap'" in capsys.readouterr().err


def test_subcommands_and_exit_codes_match_the_registry():
    registry = waiters.load().waiters
    assert set(agent_wait.SUBCOMMANDS) == set(registry)
    for name, waiter in registry.items():
        assert {int(code) for code in waiter["exits"]} == agent_wait.OUTCOMES[name]


def test_script_entrypoint_imports_the_guards_modules(tmp_path):
    proc = subprocess.run(
        [sys.executable, agent_wait.__file__, "pid", "999999999"],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "XDG_RUNTIME_DIR": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    assert "EXITED: pid 999999999: not running" in proc.stdout
