#!/usr/bin/python3
"""Wait for one thing outside the shell -- a pull request, a GitHub Actions run, a published
package, a process or a long command -- bounded, one watcher per target, with progress on
stderr, and exit with a code naming the outcome. The kinds are policy.json's `waiters`; the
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
import waiters
import worktree_prune
import pr_wait

# pylint: enable=wrong-import-position

OK, ERROR, FAILED = pr_wait.OK, pr_wait.ERROR, pr_wait.CHECKS_FAILED
CANCELLED, TIMEOUT, ALREADY_WATCHING = pr_wait.CLOSED, pr_wait.TIMEOUT, pr_wait.ALREADY_WATCHING
CMD_TIMEOUT = 124
NOT_FOUND = 127
OUTCOMES = {
    "pr": {0, 1, 2, 3, 4, 5, 6, 7, 8},
    "run": {OK, ERROR, FAILED, CANCELLED, TIMEOUT, ALREADY_WATCHING},
    "pkg": {OK, ERROR, TIMEOUT, ALREADY_WATCHING},
    "pid": {OK, ERROR, TIMEOUT, ALREADY_WATCHING},
    "cmd": {OK, CMD_TIMEOUT, ALREADY_WATCHING},
}
HEARTBEAT = 300
SHA = re.compile(r"[0-9a-f]{40}")
RUN_FIELDS = "databaseId,status,conclusion,url,workflowName,displayTitle,jobs"
RUN_PASSED = frozenset({"success", "neutral", "skipped"})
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

clock = time.monotonic
sleep = time.sleep


class Progress:
    """A progress line on stderr when the state changes, and at least every HEARTBEAT."""

    def __init__(self, kind, target):
        self.label = f"agent-wait {kind} {target}"
        self.start = clock()
        self.polls = 0
        self.last = None
        self.logged = 0.0

    def age(self):
        return clock() - self.start

    def update(self, state):
        self.polls += 1
        age = self.age()
        if state != self.last or age - self.logged >= HEARTBEAT:
            stamp = pr_wait.elapsed(age)
            print(f"{self.label} [{stamp}] #{self.polls} {state}", file=sys.stderr, flush=True)
            self.last, self.logged = state, age


def finish(code, outcome, target, advice):
    print(f"agent-wait: {outcome}: {target}: {advice}", flush=True)
    return code


def lock(kind, key):
    """The held lock for one target of a kind, or the holder's pid string if another has it."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{kind}-{key}")[:120]
    return pr_wait.acquire(name, owner="agent-wait")


def already(kind, target, holder):
    return finish(
        ALREADY_WATCHING,
        "ALREADY_WATCHING",
        target,
        f"another agent-wait {kind} (pid {holder}) watches it; wait for that one to exit",
    )


def gaps(interval, factor=1.0, ceiling=None):
    """Seconds between polls: interval, growing by factor up to ceiling."""
    while True:
        yield interval
        interval = min(interval * factor, ceiling or interval * factor)


def poll(check, progress, timeout, intervals, nap=None):
    """Call check() -> (verdict or None, state) until a verdict, napping between calls (nap
    may return early); return the verdict, or None once timeout seconds have passed."""
    nap = nap or sleep
    for gap in intervals:
        verdict, state = check()
        progress.update(state)
        if verdict is not None:
            return verdict
        left = timeout - progress.age()
        if left <= 0:
            return None
        nap(min(gap, left))
    return None


def gh_json(args):
    proc = pr_wait.gh(args)
    if proc.returncode:
        raise pr_wait.GhError(proc.stderr.strip() or f"gh {' '.join(args)} failed")
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def repo_of(url):
    """owner/repo from a GitHub URL."""
    parts = urllib.parse.urlparse(url).path.strip("/").split("/")
    return "/".join(parts[:2])


def origin_matches(project, repo):
    ok, url, _ = worktree_prune.git(
        project, "config", "--get", f"remote.{worktree_prune.REMOTE}.url"
    )
    found = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", url) if ok else None
    return bool(found) and found.group(1).lower() == repo.lower()


def cleanup(args):
    """After a merge, prune the PR's branch and worktree in this checkout; return report lines."""
    view = gh_json(gh_args(args, "pr", "view", args.pr, "--json", "headRefName,state,url"))
    view = view if isinstance(view, dict) else {}
    if view.get("state") != "MERGED" or not view.get("headRefName"):
        return ["PR not merged: nothing to clean up"]
    project = commits.project_dir({"cwd": os.getcwd()})
    repo = repo_of(view.get("url", ""))
    if not origin_matches(project, repo):
        return [f"{project} is not a checkout of {repo}: nothing cleaned"]
    return worktree_prune.prune(project, only={view["headRefName"]})


def wait_pr(argv):
    args = pr_wait.parse_args(argv, prog="agent-wait pr")
    code = pr_wait.run(args)
    if code == OK and args.merge:
        try:
            lines = cleanup(args)
        except pr_wait.GhError as err:
            lines = [f"skipped: {err}"]
        for line in lines:
            print(f"agent-wait: cleanup: {line}", flush=True)
    return code


def gh_args(args, *rest):
    return list(rest) + (["-R", args.repo] if args.repo else [])


def find_run(args, progress):
    """The run id args.target names, waiting up to --settle for a workflow@ref run to appear."""
    if args.target.isdigit():
        return args.target
    workflow, sep, ref = args.target.rpartition("@")
    if not sep or not workflow or not ref:
        raise pr_wait.GhError(f"expected a run id or workflow@ref, not {args.target!r}")
    sha = ref
    if not SHA.fullmatch(ref):
        repo = args.repo or "{owner}/{repo}"
        sha = pr_wait.gh(["api", f"repos/{repo}/commits/{ref}", "--jq", ".sha"])
        if sha.returncode:
            raise pr_wait.GhError(sha.stderr.strip() or f"cannot resolve {ref}")
        sha = sha.stdout.strip()
    listing = gh_args(args, "run", "list", "--workflow", workflow, "--commit", sha)
    listing += ["--limit", "1", "--json", "databaseId"]

    def check():
        runs = gh_json(listing) or []
        if runs:
            return str(runs[0]["databaseId"]), f"found run {runs[0]['databaseId']}"
        return None, f"no {workflow} run for {sha[:12]} yet"

    return poll(check, progress, args.settle, gaps(args.interval))


def run_verdict(view):
    """(code, outcome, advice) for a completed run, else None, and its progress state."""
    jobs = view.get("jobs") or []
    done = sum(1 for job in jobs if job.get("status") == "completed")
    state = f"status={view.get('status')} jobs {done}/{len(jobs)}"
    if view.get("status") != "completed":
        return None, state
    conclusion = view.get("conclusion") or ""
    if conclusion in RUN_PASSED:
        return (OK, "SUCCESS", f"{conclusion}; nothing more to do"), state
    if conclusion == "cancelled":
        return (CANCELLED, "CANCELLED", "the run was cancelled; rerun it if needed"), state
    failed = sorted(
        job.get("name", "?") for job in jobs if job.get("conclusion") not in RUN_PASSED | {None, ""}
    )
    advice = f"{conclusion}: {', '.join(failed) or 'see the run'}; `gh run view --log-failed`"
    return (FAILED, "FAILED", advice), state


def wait_run(argv):
    parser = argparse.ArgumentParser(prog="agent-wait run", description="Wait for an Actions run.")
    parser.add_argument("target", help="run id, or workflow@ref (ref a branch, tag or sha)")
    parser.add_argument("-R", "--repo", help="OWNER/REPO, passed to gh")
    parser.add_argument("--timeout", type=float, default=3600)
    parser.add_argument("--interval", type=float, default=30)
    parser.add_argument("--settle", type=float, default=300, help="seconds for a run to appear")
    args = parser.parse_args(argv)
    progress = Progress("run", args.target)
    run_id = find_run(args, progress)
    if run_id is None:
        return finish(TIMEOUT, "TIMEOUT", args.target, "no run appeared; check the workflow's on:")
    view_args = gh_args(args, "run", "view", run_id, "--json", RUN_FIELDS)
    view = gh_json(view_args)
    url = view.get("url") or run_id
    held = lock("run", f"{repo_of(url)}-{run_id}" if "/" in url else run_id)
    if isinstance(held, str):
        return already("run", url, held)
    views = [view]
    with held:
        verdict = poll(
            lambda: run_verdict(views.pop() if views else gh_json(view_args)),
            progress,
            args.timeout,
            gaps(args.interval),
        )
    if verdict is None:
        return finish(TIMEOUT, "TIMEOUT", url, f"gave up after {pr_wait.elapsed(progress.age())}")
    return finish(verdict[0], verdict[1], url, verdict[2])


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


def pypi(name, version):
    """Found once the JSON API has the release and the simple index lists a file of it."""
    status, _ = fetch(f"{base('pypi')}/pypi/{name}/{version}/json")
    if status != 200:
        return None, f"json={status}"
    url = f"{base('pypi')}/simple/{canonical(name).replace('_', '-')}/"
    status, body = fetch(url, {"Accept": "application/vnd.pypi.simple.v1+json"})
    if status != 200:
        return None, f"json=200 simple={status}"
    files = [f.get("filename", "") for f in json.loads(body).get("files", [])]
    if any(lists(f, name, version) for f in files):
        return True, "json=200 simple=listed"
    return None, "json=200 simple=missing"


def npm(name, version):
    url = f"{base('npm')}/{urllib.parse.quote(name, safe='@')}"
    status, body = fetch(url, {"Accept": "application/vnd.npm.install-v1+json"})
    if status != 200:
        return None, f"packument={status}"
    if version in json.loads(body).get("versions", {}):
        return True, "version listed"
    return None, "version missing"


def docker_manifest(image):
    try:
        proc = subprocess.run(
            ["docker", "manifest", "inspect", image], capture_output=True, check=False, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        return False, f"docker manifest inspect: {err}"
    return (True, "docker manifest found") if proc.returncode == 0 else (None, "docker: missing")


def ghcr(repo, tag):
    """Found once the registry serves the tag's manifest, asked with an anonymous pull token."""
    host = urllib.parse.urlparse(base("ghcr")).netloc
    query = urllib.parse.urlencode({"scope": f"repository:{repo}:pull", "service": host})
    status, body = fetch(f"{base('ghcr')}/token?{query}")
    if status in (401, 403):
        return docker_manifest(f"{host}/{repo}:{tag}")
    if status != 200:
        return None, f"token={status}"
    token = json.loads(body).get("token", "")
    headers = {"Authorization": f"Bearer {token}", "Accept": MANIFEST_TYPES}
    status, _ = fetch(f"{base('ghcr')}/v2/{repo}/manifests/{tag}", headers)
    if status in (401, 403):
        return docker_manifest(f"{host}/{repo}:{tag}")
    return (True, "manifest=200") if status == 200 else (None, f"manifest={status}")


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


def wait_pkg(argv):
    parser = argparse.ArgumentParser(prog="agent-wait pkg", description="Wait for a release.")
    parser.add_argument("registry", choices=sorted(REGISTRIES))
    parser.add_argument("spec", help="name==version, or owner/image:tag for ghcr")
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--interval", type=float, default=10, help="first poll gap; it grows")
    parser.add_argument("--max-interval", type=float, default=120)
    args = parser.parse_args(argv)
    target = f"{args.registry}:{args.spec}"
    try:
        probe, probe_args = parse_package(args.registry, args.spec)
    except ValueError as err:
        return finish(ERROR, "ERROR", target, str(err))
    held = lock("pkg", target)
    if isinstance(held, str):
        return already("pkg", target, held)
    progress = Progress("pkg", target)
    with held:
        found = poll(
            lambda: probe(*probe_args),
            progress,
            args.timeout,
            gaps(args.interval, 1.5, args.max_interval),
        )
    if found is None:
        return finish(
            TIMEOUT,
            "TIMEOUT",
            target,
            f"gave up after {pr_wait.elapsed(progress.age())}; last {progress.last}",
        )
    if found is False:
        return finish(ERROR, "ERROR", target, progress.last)
    return finish(OK, "PUBLISHED", target, "resolvable from the registry")


def proc_stat(pid):
    """(state letter, start time) of a process from /proc, else None once it is gone."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            fields = handle.read().rpartition(")")[2].split()
    except OSError:
        return None
    return fields[0], fields[19]


def alive(pid):
    stat = proc_stat(pid)
    return stat is not None and stat[0] not in ("Z", "X")


def wait_pid(argv):
    parser = argparse.ArgumentParser(prog="agent-wait pid", description="Wait for a process.")
    parser.add_argument("pid", type=int)
    parser.add_argument("--timeout", type=float, default=3600)
    parser.add_argument("--interval", type=float, default=30, help="seconds between progress")
    args = parser.parse_args(argv)
    target = f"pid {args.pid}"
    stat = proc_stat(args.pid)
    if args.pid <= 0 or stat is None or not alive(args.pid):
        return finish(OK, "EXITED", target, "not running")
    held = lock("pid", f"{args.pid}-{stat[1]}")
    if isinstance(held, str):
        return already("pid", target, held)
    progress = Progress("pid", str(args.pid))
    try:
        handle = os.pidfd_open(args.pid)
    except OSError:
        handle = None
    with held:

        def check():
            return (None if alive(args.pid) else True), "running"

        def nap(seconds):
            if handle is None:
                sleep(seconds)
            else:
                select.select([handle], [], [], seconds)

        try:
            found = poll(check, progress, args.timeout, gaps(args.interval), nap)
        finally:
            if handle is not None:
                os.close(handle)
    if found is None:
        return finish(TIMEOUT, "TIMEOUT", target, f"still running after {args.timeout:g}s")
    return finish(OK, "EXITED", target, f"exited after {pr_wait.elapsed(progress.age())}")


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
    common = worktree_prune.git(top, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common[1]) / "agent-wait" / filename


def tail(path, lines):
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - 64 * 1024))
        text = handle.read().decode("utf-8", "replace")
    return text.splitlines()[-lines:] if lines > 0 else []


def stop(proc):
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


def wait_cmd(argv):
    split = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(
        prog="agent-wait cmd", description="Run a command, keeping its whole output in a log."
    )
    parser.add_argument("--log", help="log file (default: a gitignored dir of the repo)")
    parser.add_argument("--tail", type=int, default=20, help="log lines printed on exit")
    parser.add_argument("--timeout", type=float, default=3600)
    parser.add_argument("--interval", type=float, default=30, help="seconds between progress")
    args = parser.parse_args(argv[:split])
    command = argv[split + 1 :]
    if not command:
        parser.error("give the command after --")
    log = Path(args.log) if args.log else default_log(command)
    log.parent.mkdir(parents=True, exist_ok=True)
    held = lock("cmd", hashlib.sha1(str(log.resolve()).encode()).hexdigest()[:16])
    if isinstance(held, str):
        return already("cmd", str(log), held)
    progress = Progress("cmd", command[0])
    with held, open(log, "wb") as out:
        try:
            proc = subprocess.Popen(  # pylint: disable=consider-using-with
                command,
                stdout=out,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as err:
            return finish(NOT_FOUND, "NOT_RUN", str(log), str(err))
        print(f"agent-wait: cmd: pid {proc.pid}: log {log}", file=sys.stderr, flush=True)

        def check():
            code = proc.poll()
            state = "running" if code is None else f"exited {code}"
            return code, f"{state} pid={proc.pid} log={log.stat().st_size}B"

        def nap(seconds):
            try:
                proc.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                pass

        code = poll(check, progress, args.timeout, gaps(args.interval), nap)
        if code is None:
            stop(proc)
    for line in tail(log, args.tail):
        print(line)
    if code is None:
        return finish(CMD_TIMEOUT, "TIMEOUT", str(log), f"killed after {args.timeout:g}s")
    return finish(code, f"EXIT {code}", str(log), "full output in the log")


SUBCOMMANDS = {"pr": wait_pr, "run": wait_run, "pkg": wait_pkg, "pid": wait_pid, "cmd": wait_cmd}


def usage():
    lines = ["usage: agent-wait <kind> ...  (run it in the background)", ""]
    for waiter in waiters.load().waiters.values():
        exits = ", ".join(f"{code} {what}" for code, what in waiter["exits"].items())
        lines += [f"  {waiter['usage']}", f"      waits for {waiter['waits_for']}"]
        lines += [f"      exit: {exits}"]
    return "\n".join(lines)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(usage())
        return OK if argv else ERROR
    if argv[0] not in SUBCOMMANDS:
        print(f"agent-wait: unknown kind {argv[0]!r}\n{usage()}", file=sys.stderr)
        return ERROR
    try:
        return SUBCOMMANDS[argv[0]](argv[1:])
    except pr_wait.GhError as err:
        print(err, file=sys.stderr, flush=True)
        return finish(ERROR, "ERROR", " ".join(argv), "gh failed; see the error above")


if __name__ == "__main__":
    sys.exit(main())
