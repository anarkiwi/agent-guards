#!/usr/bin/python3
"""Wait for one thing outside the shell -- a PR, an Actions run, an issue, a review, a release,
a package, a process or a long command -- bounded, one watcher per target, with a heartbeat on
stderr, exiting with a code naming the outcome. The kinds are policy.json's `waiters`; the
last line printed is `agent-wait: <OUTCOME>: <target>: <what to do next>`."""

import argparse
import hashlib
import json
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path += [str(HERE), str(HERE.parent / "guards")]
# pylint: disable=wrong-import-position
import commits
import check_results
import waiters
import worktree_prune
import gh_kinds
import watch_core as core
from watch_core import Seen, Verdict, duration

# pylint: enable=wrong-import-position

OK, ERROR, FAILED, CLOSED = core.OK, core.ERROR, core.FAILED, core.CLOSED
TIMEOUT, ALREADY_WATCHING, STALLED, ORPHANED = (
    core.TIMEOUT,
    core.ALREADY_WATCHING,
    core.STALLED,
    core.ORPHANED,
)
CMD_TIMEOUT, NOT_FOUND = core.CMD_TIMEOUT, core.NOT_FOUND
OUTCOMES = {
    "pr": set(range(11)),
    "run": {OK, ERROR, FAILED, CLOSED, TIMEOUT, ALREADY_WATCHING, STALLED, ORPHANED},
    "issue": {OK, ERROR, CLOSED, TIMEOUT, ALREADY_WATCHING, ORPHANED},
    "review": {OK, ERROR, FAILED, CLOSED, TIMEOUT, ALREADY_WATCHING, ORPHANED},
    "release": {OK, ERROR, TIMEOUT, ALREADY_WATCHING, ORPHANED},
    "pkg": {OK, ERROR, TIMEOUT, ALREADY_WATCHING, ORPHANED},
    "pid": {OK, ERROR, TIMEOUT, ALREADY_WATCHING, ORPHANED},
    "cmd": {OK, CMD_TIMEOUT, NOT_FOUND, ALREADY_WATCHING, ORPHANED},
}
DIST_END = r"(?:-|\.(?:tar\.gz|tar\.bz2|tar\.xz|tgz|zip)$)"
LOG_DIRS = ("build", "logs", ".cache", "tmp", ".agent-wait")
REGISTRIES = {
    "pypi": ("AGENT_WAIT_PYPI", "https://pypi.org"),
    "npm": ("AGENT_WAIT_NPM", "https://registry.npmjs.org"),
    "ghcr": ("AGENT_WAIT_GHCR", "https://ghcr.io"),
}
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


def origin_matches(project, repo):
    ok, url, _ = worktree_prune.git(
        project, "config", "--get", f"remote.{worktree_prune.REMOTE}.url"
    )
    found = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", url) if ok else None
    return bool(found) and found.group(1).lower() == repo.lower()


def cleanup(pull):
    """After a merge, prune the PR's branch and worktree in this checkout; return report lines."""
    branch = (pull.get("head") or {}).get("ref")
    if not pull.get("merged") or not branch:
        return ["PR not merged: nothing to clean up"]
    project = commits.project_dir({"cwd": os.getcwd()})
    repo = ((pull.get("base") or {}).get("repo") or {}).get("full_name", "")
    if not origin_matches(project, repo):
        return [f"{project} is not a checkout of {repo}: nothing cleaned"]
    return worktree_prune.prune(project, only={branch})


def wait_pr(argv, prog="agent-wait"):
    verdict, url, extra = gh_kinds.wait_pr(argv, prog)
    code = core.finish(prog, verdict, url)
    if code == OK and extra["merge"]:
        for line in cleanup(extra["pull"] or {}):
            print(f"{prog}: cleanup: {line}", flush=True)
    return code


def github(kind):
    """The subcommand running a GitHub kind and printing its final line."""

    def wait(argv, prog="agent-wait"):
        verdict, url, _ = kind(argv, prog)
        return core.finish(prog, verdict, url)

    return wait


def fetch(url, headers=None):
    """(HTTP status or None, body bytes or error text) for a GET."""
    request = urllib.request.Request(url, headers={"User-Agent": "agent-wait", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        return err.code, b""
    except (urllib.error.URLError, OSError) as err:
        return None, str(err)


def base(registry):
    env, default = REGISTRIES[registry]
    return (os.environ.get(env) or default).rstrip("/")


def canonical(name):
    return re.sub(r"[-_.]+", "_", name).lower()


def lists(filename, name, version):
    match = re.match(rf"^(.+?)-{re.escape(version)}{DIST_END}", filename)
    return bool(match) and canonical(match.group(1)) == canonical(name)


def published():
    return Verdict(OK, "PUBLISHED", "resolvable from the registry")


def pypi(name, version):
    """Found once the JSON API has the release and the simple index lists a file of it."""
    status, _ = fetch(f"{base('pypi')}/pypi/{name}/{version}/json")
    if status != 200:
        return Seen(f"json={status}")
    url = f"{base('pypi')}/simple/{canonical(name).replace('_', '-')}/"
    status, body = fetch(url, {"Accept": "application/vnd.pypi.simple.v1+json"})
    if status != 200:
        return Seen(f"json=200 simple={status}")
    files = [f.get("filename", "") for f in json.loads(body).get("files", [])]
    if any(lists(f, name, version) for f in files):
        return Seen("json=200 simple=listed", verdict=published())
    return Seen("json=200 simple=missing")


def npm(name, version):
    url = f"{base('npm')}/{urllib.parse.quote(name, safe='@')}"
    status, body = fetch(url, {"Accept": "application/vnd.npm.install-v1+json"})
    if status != 200:
        return Seen(f"packument={status}")
    if version in json.loads(body).get("versions", {}):
        return Seen("version listed", verdict=published())
    return Seen("version missing")


def docker_manifest(image):
    try:
        proc = subprocess.run(
            ["docker", "manifest", "inspect", image], capture_output=True, check=False, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        text = f"docker manifest inspect: {err}"
        return Seen(text, verdict=Verdict(ERROR, "ERROR", text))
    if proc.returncode == 0:
        return Seen("docker manifest found", verdict=published())
    return Seen("docker: missing")


def ghcr(repo, tag):
    """Found once the registry serves the tag's manifest, asked with an anonymous pull token."""
    host = urllib.parse.urlparse(base("ghcr")).netloc
    query = urllib.parse.urlencode({"scope": f"repository:{repo}:pull", "service": host})
    status, body = fetch(f"{base('ghcr')}/token?{query}")
    if status in (401, 403):
        return docker_manifest(f"{host}/{repo}:{tag}")
    if status != 200:
        return Seen(f"token={status}")
    token = json.loads(body).get("token", "")
    headers = {"Authorization": f"Bearer {token}", "Accept": MANIFEST_TYPES}
    status, _ = fetch(f"{base('ghcr')}/v2/{repo}/manifests/{tag}", headers)
    if status in (401, 403):
        return docker_manifest(f"{host}/{repo}:{tag}")
    if status == 200:
        return Seen("manifest=200", verdict=published())
    return Seen(f"manifest={status}")


def parse_package(registry, spec):
    """(probe, args) for a registry and its spec, else raise ValueError."""
    if registry == "ghcr":
        image = spec.removeprefix("ghcr.io/")
        repo, sep, tag = image.rpartition(":")
        if not sep or "/" not in repo or not tag or "/" in tag:
            raise ValueError(f"expected owner/image:tag, not {spec!r}")
        return ghcr, (repo.lower(), tag)
    name, sep, version = spec.partition("==")
    if not sep or not name or not version:
        raise ValueError(f"expected name==version, not {spec!r}")
    return (pypi if registry == "pypi" else npm), (name, version)


def wait_pkg(argv, prog="agent-wait"):
    parser = argparse.ArgumentParser(prog=f"{prog} pkg", description="Wait for a release.")
    parser.add_argument("registry", choices=sorted(REGISTRIES))
    parser.add_argument("spec", help="name==version, or owner/image:tag for ghcr")
    gh_kinds.add_common(parser, interval=10, timeout=1800)
    parser.add_argument("--max-interval", type=float, default=120)
    args = parser.parse_args(argv)
    target = f"{args.registry}:{args.spec}"
    try:
        probe, probe_args = parse_package(args.registry, args.spec)
    except ValueError as err:
        return core.finish(prog, Verdict(ERROR, "ERROR", str(err)), target)
    verdict = gh_kinds.watch_for(args, "pkg", target, f"pkg {target}", target).run(
        lambda: probe(*probe_args), core.gaps(args.interval, 1.5, args.max_interval)
    )
    return core.finish(prog, verdict, target)


def wait_pid(argv, prog="agent-wait"):
    parser = argparse.ArgumentParser(prog=f"{prog} pid", description="Wait for a process.")
    parser.add_argument("pid", type=int)
    gh_kinds.add_common(parser)
    args = parser.parse_args(argv)
    target = f"pid {args.pid}"
    stat = core.proc_stat(args.pid) if args.pid > 0 else None
    if stat is None or not core.alive(args.pid):
        return core.finish(prog, Verdict(OK, "EXITED", "not running"), target)
    try:
        handle = os.pidfd_open(args.pid)
    except OSError:
        handle = None

    start = core.clock()

    def check():
        if core.alive(args.pid, stat[2]):
            return Seen(f"running ({core.comm(args.pid) or '?'})")
        advice = f"exited after {duration(core.clock() - start)}"
        return Seen("exited", verdict=Verdict(OK, "EXITED", advice))

    def nap(seconds):
        if handle is None:
            core.sleep(seconds)
        else:
            select.select([handle], [], [], seconds)

    try:
        verdict = gh_kinds.watch_for(args, "pid", f"{args.pid}-{stat[2]}", target, target).run(
            check, core.gaps(args.interval), nap
        )
    finally:
        if handle is not None:
            os.close(handle)
    return core.finish(prog, verdict, target)


def default_log(command):
    """A fresh log path: in a gitignored directory of the cwd's repo, else its git dir, else
    $TMPDIR."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(command[0]))[:40]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    filename = f"{stamp}-{os.getpid()}-{name}.log"
    ok, top, _ = worktree_prune.git(os.getcwd(), "rev-parse", "--show-toplevel")
    if not ok:
        return Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / "agent-wait" / filename
    for candidate in LOG_DIRS:
        probe = Path(top) / candidate / "agent-wait" / filename
        if worktree_prune.git(top, "check-ignore", "-q", str(probe))[0]:
            return probe
    common_dir = worktree_prune.git(top, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common_dir[1]) / "agent-wait" / filename


def tail(path, lines):
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - 64 * 1024))
        text = handle.read().decode("utf-8", "replace")
    return text.splitlines()[-lines:] if lines > 0 else []


def stop_group(proc):
    """End a command's whole process group: TERM, then KILL if it lingers."""
    for sig, grace in ((signal.SIGTERM, 10), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.wait(timeout=grace)
            break
        except subprocess.TimeoutExpired:
            continue
    proc.wait()


class Command:
    """`agent-wait cmd`: the command, started on the first poll once the target is claimed."""

    def __init__(self, command, log, out, prog):
        self.command, self.log, self.out, self.prog = command, log, out, prog
        self.proc = None
        self.before = None
        self.offset = 0

    def check(self):
        if self.proc is None:
            self.before = check_results.start(self.command)
            self.offset = self.out.tell()
            try:
                self.proc = subprocess.Popen(  # pylint: disable=consider-using-with
                    self.command,
                    stdout=self.out,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as err:
                return Seen("not run", verdict=Verdict(NOT_FOUND, "NOT_RUN", str(err)))
            print(f"{self.prog}: cmd: pid {self.proc.pid}: log {self.log}", file=sys.stderr)
        code = self.proc.poll()
        if code is None:
            return Seen("running", f"running pid {self.proc.pid}, log {self.log.stat().st_size}B")
        check_results.finish(self.before, code, self.log, self.offset)
        return Seen(
            f"exited {code}", verdict=Verdict(code, f"EXIT {code}", "full output in the log")
        )

    def nap(self, seconds):
        try:
            self.proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            pass

    def end(self):
        if self.proc is not None and self.proc.poll() is None:
            stop_group(self.proc)


def wait_cmd(argv, prog="agent-wait"):
    split = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(
        prog=f"{prog} cmd", description="Run a command, keeping its whole output in a log."
    )
    parser.add_argument("--log", help="log file (default: a gitignored dir of the repo)")
    parser.add_argument("--tail", type=int, default=20, help="log lines printed on exit")
    gh_kinds.add_common(parser)
    args = parser.parse_args(argv[:split])
    command = argv[split + 1 :]
    if not command:
        parser.error("give the command after --")
    log = Path(args.log) if args.log else default_log(command)
    log.parent.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(str(log.resolve()).encode()).hexdigest()[:16]
    with open(log, "ab") as out:
        run = Command(command, log, out, prog)
        try:
            verdict = gh_kinds.watch_for(
                args, "cmd", key, f"cmd {os.path.basename(command[0])}", str(log), log=str(log)
            ).run(run.check, core.gaps(args.interval), run.nap)
        finally:
            run.end()
    if verdict.code == TIMEOUT:
        verdict = Verdict(CMD_TIMEOUT, "TIMEOUT", f"killed after {args.timeout:g}s")
    if verdict.code != ALREADY_WATCHING:
        for line in tail(log, args.tail):
            print(line)
    return core.finish(prog, verdict, str(log))


def matches(record, words):
    """Whether a stop request names this record: its pid, or its kind and target."""
    if len(words) == 1 and words[0].isdigit():
        return str(record.get("pid")) == words[0]
    text = " ".join(words)
    kind = record.get("kind")
    names = {record.get("label"), record.get("target"), record.get("key")}
    names |= {f"{kind} {record.get('spec')}", f"{kind} {record.get('key')}"}
    return text in names


def show(argv, prog="agent-wait"):
    parser = argparse.ArgumentParser(prog=f"{prog} list", description="List live watchers.")
    parser.add_argument("--json", action="store_true", help="print the records as JSON")
    args = parser.parse_args(argv)
    found = [data for _, data in core.records()]
    if args.json:
        print(json.dumps(found, indent=2, sort_keys=True))
        return OK
    if not found:
        print("no live watchers")
        return OK
    now = core.wall()
    print(f"{'PID':>8} {'AGE':>6} {'BEAT':>6}  {'WATCHER':<24} STATE")
    for data in found:
        host = data.get("host", "?")
        where = "" if host == core.HOST else f" @{host.split('/')[0]}"
        print(
            f"{data.get('pid', '?'):>8} {duration(now - data.get('started', now)):>6} "
            f"{duration(now - data.get('beat', now)):>6}  {data.get('label', '?') + where:<24} "
            f"{data.get('state', '')}"
        )
    return OK


def stop(argv, prog="agent-wait"):
    parser = argparse.ArgumentParser(
        prog=f"{prog} stop", description="Stop a live watcher: SIGTERM, then SIGKILL."
    )
    parser.add_argument("target", nargs="+", help="a watcher's pid, or its kind and target")
    parser.add_argument("--grace", type=float, default=core.STOP_GRACE, help="seconds before KILL")
    args = parser.parse_args(argv)
    chosen = [(path, data) for path, data in core.records() if matches(data, args.target)]
    if not chosen:
        print(f"{prog}: no live watcher matches {' '.join(args.target)}", file=sys.stderr)
        return ERROR
    code = OK
    for path, data in chosen:
        label = f"{data.get('label')} (pid {data.get('pid')})"
        if data.get("host") != core.HOST:
            print(f"{prog}: {label} runs on {data.get('host')}; stop it there")
            code = ERROR
            continue
        if core.terminate(data["pid"], data.get("start"), args.grace):
            path.unlink(missing_ok=True)
            print(f"{prog}: stopped {label}")
        else:
            print(f"{prog}: could not stop {label}")
            code = ERROR
    return code


SUBCOMMANDS = {
    "pr": wait_pr,
    "run": github(gh_kinds.wait_run),
    "issue": github(gh_kinds.wait_issue),
    "review": github(gh_kinds.wait_review),
    "release": github(gh_kinds.wait_release),
    "pkg": wait_pkg,
    "pid": wait_pid,
    "cmd": wait_cmd,
}
CONTROLS = {"list": show, "stop": stop}


def usage():
    lines = ["usage: agent-wait <kind> ...  (run it in the background)", ""]
    for waiter in waiters.load().waiters.values():
        exits = ", ".join(f"{code} {what}" for code, what in waiter["exits"].items())
        lines += [f"  {waiter['usage']}", f"      waits for {waiter['waits_for']}"]
        lines += [f"      exit: {exits}"]
    lines += [
        "",
        "  agent-wait list [--json]               live watchers: pid, age, last beat, state",
        "  agent-wait stop <pid | kind target>    SIGTERM a watcher, SIGKILL after --grace",
        "",
        "every kind takes --timeout, --interval and --heartbeat (seconds; a progress line at",
        "least every heartbeat); GitHub kinds take -R OWNER/REPO; pr and run take --queue-limit",
        "and --stall-grace. A stopped watcher exits 143.",
    ]
    return "\n".join(lines)


def main(argv=None, prog="agent-wait"):
    argv = sys.argv[1:] if argv is None else list(argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(usage())
        return OK if argv else ERROR
    command = SUBCOMMANDS.get(argv[0]) or CONTROLS.get(argv[0])
    if command is None:
        print(f"{prog}: unknown kind {argv[0]!r}\n{usage()}", file=sys.stderr)
        return ERROR
    core.records()
    try:
        return command(argv[1:], prog)
    except (gh_kinds.GhError, core.Transient) as err:
        print(err, file=sys.stderr, flush=True)
        failed = Verdict(ERROR, "ERROR", "gh failed; see the error above")
        return core.finish(prog, failed, " ".join(argv))


if __name__ == "__main__":
    sys.exit(main())
