#!/usr/bin/python3
"""The GitHub kinds of agent-wait -- pr, run, issue, review, release -- on one REST client
that polls with conditional requests (ETag / If-None-Match), and the stall judgement of
queued and overlong Actions jobs."""

import argparse
import base64
import datetime
import fnmatch
import json
import re
import subprocess
import sys
import urllib.parse

import merge_turn
import waiters
import watch_core as core
from watch_core import Seen, Transient, Verdict, duration

GH_TIMEOUT = 120
DEFAULT_JOB_MINUTES = 360
QUEUE_LIMIT = waiters.QUEUE_LIMIT
STALL_GRACE = 5 * 60
SETTLE = 120
SINCE_SLACK = 600
SHA = re.compile(r"[0-9a-f]{40}")
JOB_URL = re.compile(r"/actions/runs/(\d+)/job/(\d+)")
PR_URL = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")
FAILED_CONCLUSIONS = frozenset(
    {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
)
FAILED_STATES = frozenset({"FAILURE", "ERROR"})
PENDING_STATES = frozenset({"PENDING", "EXPECTED"})
QUEUED = frozenset({"QUEUED", "WAITING", "PENDING", "REQUESTED"})
BLOCKED_STATES = frozenset({"BLOCKED", "DRAFT"})
RUN_PASSED = frozenset({"success", "neutral", "skipped"})
METHODS = ("squash", "merge", "rebase")
DECISIONS = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


class GhError(Exception):
    """A gh command failed for good; the message is its error."""


def gh(args):
    """Run gh with args and return the CompletedProcess; a hung gh is a Transient."""
    try:
        return subprocess.run(
            ["gh", *args], capture_output=True, text=True, check=False, timeout=GH_TIMEOUT
        )
    except subprocess.TimeoutExpired as err:
        raise Transient(f"gh {' '.join(args[:3])} timed out") from err


def parse_response(text):
    """(HTTP status or None, lower-cased headers, body) from `gh api -i` output."""
    parts = re.split(r"\r?\n\r?\n", text or "", maxsplit=1)
    head, body = parts[0], parts[1] if len(parts) > 1 else ""
    lines = head.splitlines()
    match = re.match(r"HTTP/\S+ (\d{3})", lines[0]) if lines else None
    if not match:
        return None, {}, text
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return int(match.group(1)), headers, body


class Api:
    """GET through `gh api`, revalidating each path's last body with its ETag so an
    unchanged resource costs a 304."""

    def __init__(self):
        self.cache = {}
        self.calls = 0

    def get(self, path, missing=False):
        """The JSON at path; None for a 404 when missing; GhError or Transient on failure."""
        args = ["api", "-i", "-H", "Accept: application/vnd.github+json"]
        cached = self.cache.get(path)
        if cached:
            args += ["-H", f"If-None-Match: {cached[0]}"]
        self.calls += 1
        proc = gh(args + [path])
        status, headers, body = parse_response(proc.stdout)
        if status == 304 and cached:
            return cached[1]
        if status == 404 and missing:
            return None
        if status is None or status >= 500 or status == 429:
            raise Transient(proc.stderr.strip() or f"HTTP {status} for {path}")
        if status == 403 and headers.get("x-ratelimit-remaining") == "0":
            raise Transient(f"rate limited until {headers.get('x-ratelimit-reset')}")
        if proc.returncode or status >= 400:
            raise GhError(proc.stderr.strip() or f"HTTP {status} for {path}")
        data = json.loads(body) if body.strip() else None
        if headers.get("etag"):
            self.cache[path] = (headers["etag"], data)
        return data


def timestamp(text):
    """Epoch seconds of a GitHub ISO-8601 time, else None."""
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def resolve_repo(api, repo):
    """OWNER/REPO: the one given, else the current checkout's GitHub repo."""
    if repo:
        return repo
    data = api.get("repos/{owner}/{repo}")
    return data["full_name"]


def job_limits(text):
    """{job id or name: timeout-minutes or None} from a workflow file's text."""
    import yaml  # pylint: disable=import-outside-toplevel

    jobs = (yaml.safe_load(text) or {}).get("jobs") or {}
    limits = {}
    for key, job in jobs.items():
        job = job if isinstance(job, dict) else {}
        minutes = job.get("timeout-minutes")
        minutes = minutes if isinstance(minutes, (int, float)) else None
        limits[str(key)] = minutes
        if isinstance(job.get("name"), str) and "${{" not in job["name"]:
            limits[job["name"]] = minutes
    return limits


class Limits:
    """Each Actions job's timeout-minutes, read once per workflow file and commit."""

    def __init__(self, api, repo):
        self.api, self.repo = api, repo
        self.runs = {}
        self.files = {}

    def workflow(self, run_id):
        """(path, head sha) of a run, remembered."""
        if run_id not in self.runs:
            run = self.api.get(f"repos/{self.repo}/actions/runs/{run_id}") or {}
            self.runs[run_id] = (run.get("path", ""), run.get("head_sha", ""))
        return self.runs[run_id]

    def jobs(self, path, sha):
        if (path, sha) not in self.files:
            limits = {}
            if path and sha:
                quoted = urllib.parse.quote(path.split("@")[0])
                try:
                    data = self.api.get(f"repos/{self.repo}/contents/{quoted}?ref={sha}", True)
                    if data and data.get("content"):
                        limits = job_limits(base64.b64decode(data["content"]).decode())
                except (GhError, Transient, ValueError, ImportError, AttributeError):
                    limits = {}
            self.files[(path, sha)] = limits
        return self.files[(path, sha)]

    def minutes(self, name, path, sha):
        """The job's timeout-minutes, else GitHub's default."""
        limits = self.jobs(path, sha)
        for candidate in (name, name.split(" (")[0], name.split(" / ")[-1]):
            if limits.get(candidate):
                return limits[candidate]
        return DEFAULT_JOB_MINUTES

    def for_url(self, name, url):
        """The timeout-minutes of an Actions job by its URL; None for another app's check."""
        match = JOB_URL.search(url or "")
        if not match:
            return None
        try:
            return self.minutes(name, *self.workflow(match.group(1)))
        except (GhError, Transient):
            return DEFAULT_JOB_MINUTES


class Stall:
    """Judges pending jobs: queued past the queue limit, or running past their
    timeout-minutes and a grace period. Queue time is counted from when this watcher
    first saw the job queued."""

    def __init__(self, queue_limit=QUEUE_LIMIT, grace=STALL_GRACE):
        self.queue_limit = queue_limit
        self.grace = grace
        self.queued_since = {}

    def describe(self, job, limit):
        """(text, key, stalled reason or None) for one pending job."""
        status = job["status"]
        if status in QUEUED:
            since = self.queued_since.setdefault(job["id"], core.clock())
            age = core.clock() - since
            text = f"{status.lower()} {duration(age)}"
            if age > self.queue_limit:
                return (
                    text,
                    status.lower(),
                    f"{status.lower()} {duration(age)} with no runner (queue limit "
                    f"{duration(self.queue_limit)})",
                )
            return text, status.lower(), None
        self.queued_since.pop(job["id"], None)
        started = timestamp(job.get("started"))
        age = core.wall() - started if started else 0
        limit = limit or DEFAULT_JOB_MINUTES
        text = f"in_progress {duration(age)}, job limit {limit:g}m"
        if started and age > limit * 60 + self.grace:
            return (
                text,
                "in_progress",
                f"in progress {duration(age)}, past its timeout-minutes {limit:g} and "
                f"{duration(self.grace)} grace",
            )
        return text, "in_progress", None


def pending_summary(pending, stall, limit_of):
    """(text, key, stalled Verdict or None) naming the longest-pending job."""
    if not pending:
        return "", "", None
    judged = []
    for job in pending:
        text, key, stalled = stall.describe(job, limit_of(job))
        if stalled:
            return (
                f"waiting on {job['name']} ({text})",
                f"{job['name']} {key}",
                Verdict(
                    core.STALLED,
                    "STALLED",
                    f"{job['name']} {stalled}: {job.get('url') or '?'}; it needs a runner, a "
                    "cancel or a fix, not a longer wait",
                ),
            )
        judged.append((job, text, key))
    job, text, key = judged[0]
    more = f" +{len(judged) - 1} more" if len(judged) > 1 else ""
    return f"waiting on {job['name']} ({text}){more}", f"{job['name']} {key}{more}", None


def add_common(parser, interval=30, timeout=3600):
    parser.add_argument("--timeout", type=float, default=timeout, help="seconds before giving up")
    parser.add_argument("--interval", type=float, default=interval, help="seconds between polls")
    parser.add_argument(
        "--heartbeat",
        type=float,
        default=core.HEARTBEAT,
        help="most seconds between progress lines",
    )


def add_github(parser, stalls=False):
    parser.add_argument("-R", "--repo", help="OWNER/REPO (default: the current checkout's)")
    if stalls:
        parser.add_argument(
            "--queue-limit",
            type=float,
            default=QUEUE_LIMIT,
            help="seconds a job may stay queued before the wait is stalled",
        )
        parser.add_argument(
            "--stall-grace",
            type=float,
            default=STALL_GRACE,
            help="seconds past a job's timeout-minutes before the wait is stalled",
        )


def watch_for(args, kind, key, label, target, **fields):
    return core.Watch(
        kind=kind,
        key=key,
        label=label,
        target=target,
        timeout=args.timeout,
        heartbeat=args.heartbeat,
        fields=fields,
    )


def classify(item):
    """Classify a check run or a commit status as pending, failed or passed."""
    if "state" in item and "status" not in item:
        state = (item.get("state") or "").upper()
        if state in PENDING_STATES:
            return "pending"
        return "failed" if state in FAILED_STATES else "passed"
    if (item.get("status") or "").upper() != "COMPLETED":
        return "pending"
    return "failed" if (item.get("conclusion") or "").upper() in FAILED_CONCLUSIONS else "passed"


def tally(checks):
    """({passed, failed, pending: count}, sorted failed names, pending check runs)."""
    counts = {"passed": 0, "failed": 0, "pending": 0}
    failed, pending = [], []
    for item in checks:
        kind = classify(item)
        counts[kind] += 1
        if kind == "failed":
            failed.append(item["name"])
        elif kind == "pending" and "status" in item:
            pending.append(item)
    return counts, sorted(failed), pending


class Target:
    """A GitHub target: its repo, its number or name, the object last fetched for it and
    the web page it names before the first fetch."""

    kind = ""

    def __init__(self, args, api, repo=None, number=None):
        self.args, self.api = args, api
        self.repo = repo or resolve_repo(api, args.repo)
        self.number = number
        self.page = ""
        self.data = {}

    def url(self):
        return self.data.get("html_url") or f"https://github.com/{self.repo}/{self.page}"

    def check(self):
        """One poll of the target: a Seen."""
        raise NotImplementedError

    def watch(self, label, spec, **fields):
        """Wait for the target: (Verdict, its URL, the object last fetched)."""
        found = watch_for(
            self.args,
            self.kind,
            f"{self.repo}#{self.number}",
            label,
            self.url(),
            repo=self.repo,
            spec=spec,
            **fields,
        ).run(self.check, core.gaps(self.args.interval))
        return found, self.url(), self.data


def locate_pull(args, api):
    """(repo, number) of a PR given by number, URL or branch."""
    found = PR_URL.search(args.pr)
    if found:
        return found.group(1), found.group(2)
    repo = resolve_repo(api, args.repo)
    if args.pr.isdigit():
        return repo, args.pr
    proc = gh(["pr", "view", args.pr, "-R", repo, "--json", "number"])
    if proc.returncode:
        raise GhError(proc.stderr.strip() or f"no PR for {args.pr}")
    return repo, str(json.loads(proc.stdout)["number"])


CLIENTS = {
    "anarkiwi/claude": "Dockerfile.claude",
    "anarkiwi/chatgpt": "Dockerfile.codex",
    "anarkiwi/openagent": "Dockerfile.opencode",
}
GUARD_PIN = re.compile(r"FROM ghcr\.io/anarkiwi/agent-guards:(\d+\.\d+\.\d+) AS guards")


def guard_update(api, repo, pull, expected):
    """Allow only the tested Dependabot commit replacing one client pin."""
    head = pull["head"]
    if not (
        repo in CLIENTS
        and head["sha"] == expected
        and head["repo"]["full_name"] == repo
        and pull["base"]["ref"] == "main"
        and pull["user"]["login"] == "dependabot[bot]"
        and pull["changed_files"] == pull["additions"] == pull["deletions"] == 1
    ):
        return False
    files = api.get(f"repos/{repo}/compare/{pull['base']['sha']}...{expected}")["files"]
    if len(files) != 1 or files[0]["filename"] != CLIENTS[repo] or files[0]["status"] != "modified":
        return False
    changes = [
        line for line in files[0].get("patch", "").splitlines() if line.startswith(("-", "+"))
    ]
    if len(changes) != 2 or [line[0] for line in changes] != ["-", "+"]:
        return False
    old, new = (GUARD_PIN.fullmatch(line[1:]) for line in changes)
    if (
        not old
        or not new
        or tuple(map(int, old[1].split("."))) >= tuple(map(int, new[1].split(".")))
    ):
        return False
    release = api.get("repos/anarkiwi/agent-guards/releases/latest")
    return release["tag_name"] == f"v{new[1]}"


class PullRequest(Target):
    """`agent-wait pr`: a PR's checks and mergeability, and optionally its merge."""

    kind = "pr"

    def __init__(self, args, api):
        super().__init__(args, api, *locate_pull(args, api))
        self.page = f"pull/{self.number}"
        self.stall = Stall(args.queue_limit, args.stall_grace)
        self.limits = Limits(api, self.repo)
        self.settle_until = None
        self.saw_checks = False
        self.head = None
        self.merged_head = None
        self.behind = 0
        self.turn = merge_turn.Turn(self.repo, self.number) if args.merge else None

    def fetch(self):
        """(pull, checks): checks are check runs and commit statuses of the head."""
        self.data = self.api.get(f"repos/{self.repo}/pulls/{self.number}")
        sha = self.data["head"]["sha"]
        runs = self.api.get(f"repos/{self.repo}/commits/{sha}/check-runs?per_page=100")
        status = self.api.get(f"repos/{self.repo}/commits/{sha}/status")
        self.behind = self.behind_by(self.data) if self.data.get("state") == "open" else 0
        checks = [
            {
                "id": run.get("id"),
                "name": run.get("name") or "?",
                "status": (run.get("status") or "").upper(),
                "conclusion": (run.get("conclusion") or "").upper(),
                "started": run.get("started_at"),
                "url": run.get("details_url") or run.get("html_url"),
            }
            for run in (runs or {}).get("check_runs", [])
        ]
        checks += [
            {"name": s.get("context") or "?", "state": (s.get("state") or "").upper()}
            for s in (status or {}).get("statuses", [])
        ]
        return self.data, checks

    def behind_by(self, pull):
        """Commits on the base branch that the head does not contain."""
        base = urllib.parse.quote(pull["base"]["ref"], safe="/")
        found = self.api.get(f"repos/{self.repo}/compare/{base}...{pull['head']['sha']}?per_page=1")
        return (found or {}).get("behind_by", 0)

    def behind_verdict(self, pull):
        ref = pull["base"]["ref"]
        return Verdict(
            core.BEHIND,
            "BEHIND",
            f"{ref} has {self.behind or 'new'} commit(s) this branch lacks, so its checks "
            f"do not cover the merge; rebase onto origin/{ref} and force-push (or "
            "`gh pr update-branch --rebase`), then wait again",
        )

    def decide(self, pull, counts, failed):  # pylint: disable=too-many-return-statements
        """The Verdict for a final state, else None to keep waiting."""
        mergeable = {True: "MERGEABLE", False: "CONFLICTING"}.get(pull.get("mergeable"), "UNKNOWN")
        merge_state = (pull.get("mergeable_state") or "unknown").upper()
        if pull.get("merged"):
            return Verdict(core.OK, "MERGED", "merged; nothing more to do")
        if pull.get("state") == "closed":
            return Verdict(core.CLOSED, "CLOSED", "closed without merging; reopen it to continue")
        if mergeable == "CONFLICTING" or merge_state == "DIRTY":
            return Verdict(
                core.CONFLICT,
                "CONFLICT",
                "has merge conflicts with its base; rebase onto the base branch, resolve, "
                "force-push, then wait again",
            )
        if self.turn and (pull.get("draft") or merge_state == "DRAFT"):
            return Verdict(core.BLOCKED, "BLOCKED", "mark the draft ready before merging")
        if (self.behind or merge_state == "BEHIND") and not (
            self.turn and (failed or merge_state == "BLOCKED")
        ):
            return self.behind_verdict(pull)
        if failed:
            return Verdict(
                core.FAILED,
                "CHECKS_FAILED",
                f"failed checks: {', '.join(failed)}; fix and push, then wait again",
            )
        total = sum(counts.values())
        settling = not total and core.clock() < self.settle_until
        if counts["pending"] or "UNKNOWN" in (mergeable, merge_state) or settling:
            return None
        if not total and self.saw_checks:
            return Verdict(
                core.BLOCKED,
                "BLOCKED",
                f"no checks registered for {self.head[:12]} after seeing CI on this PR; "
                "verify that CI ran for this commit",
            )
        if merge_state in BLOCKED_STATES or pull.get("draft"):
            return Verdict(
                core.BLOCKED,
                "BLOCKED",
                f"checks green but merge state {merge_state.lower()}; resolve the requirement "
                "(review, draft, ...) then wait again",
            )
        return Verdict(core.OK, "READY", "ready to merge")

    def merge(self, head):
        proc = gh(
            ["pr", "merge", self.url(), f"--{self.args.method}", "--delete-branch"]
            + ["--match-head-commit", head]
        )
        pull, _ = self.fetch()
        if proc.returncode and not pull.get("merged") and pull["head"]["sha"] == head:
            print(proc.stderr.strip(), file=sys.stderr, flush=True)
            return Verdict(core.ERROR, "MERGE_FAILED", "gh pr merge failed; see its error above")
        return None

    def coordinate(self, pull, verdict):
        """Reserve integration across the BEHIND exit and the rebased head's CI."""
        eligible = verdict and verdict.outcome in ("READY", "BEHIND")
        previous = self.turn.owner
        owner = self.turn.update(pull, eligible)
        if not owner or (verdict and not eligible):
            return verdict, None
        if owner != int(self.number):
            return None, f"WAIT_TURN: {pull['base']['ref']} reserved by PR #{owner}"
        if owner != previous:
            print(
                f"PR #{owner} owns {pull['base']['ref']} after "
                f"{duration(self.turn.wait_seconds)} in the merge queue",
                file=sys.stderr,
                flush=True,
            )
        if verdict and verdict.outcome == "READY":
            self.behind = self.behind_by(pull)
            if self.behind:
                return self.behind_verdict(pull), None
        return verdict, None

    def check(self):
        pull, checks = self.fetch()
        head = pull["head"]["sha"]
        if head != self.head:
            if self.head:
                print(f"head moved {self.head[:12]} -> {head[:12]}", file=sys.stderr, flush=True)
            self.head = head
            self.settle_until = core.clock() + self.args.settle
            self.stall.queued_since.clear()
            self.merged_head = None
        self.saw_checks |= bool(checks)
        counts, failed, pending = tally(checks)
        verdict = self.decide(pull, counts, failed)
        waiting = None
        if self.turn:
            verdict, waiting = self.coordinate(pull, verdict)
        if verdict and verdict.outcome == "READY" and self.args.merge:
            if self.args.guard_update and (
                not counts["passed"]
                or not guard_update(self.api, self.repo, pull, self.args.guard_update)
            ):
                return Seen(
                    "blocked",
                    verdict=Verdict(core.BLOCKED, "BLOCKED", "not the tested agent-guards bump"),
                )
            verdict = None
            if self.merged_head != head:
                self.merged_head = head
                verdict = self.merge(head)
                if verdict is None:
                    return self.check()
        return self.summary(pull, counts, pending, verdict, waiting)

    def summary(self, pull, counts, pending, verdict, waiting):
        total = sum(counts.values())
        passed = f"{counts['passed']}/{total} passed"
        text, key, stalled = pending_summary(
            pending, self.stall, lambda job: self.limits.for_url(job["name"], job.get("url"))
        )
        if text:
            line, key = f"{text}; {passed}", f"{key}; {passed}"
        elif not total:
            line = key = "no checks yet"
        else:
            merge_state = (pull.get("mergeable_state") or "unknown").lower()
            line = key = f"{passed}; merge state {merge_state}"
        if waiting:
            return Seen(f"{waiting}; {key}", f"{waiting}; {line}", stalled)
        return Seen(key, line, verdict or stalled)


def wait_pr(argv, prog="agent-wait"):
    parser = argparse.ArgumentParser(
        prog=f"{prog} pr" if prog == "agent-wait" else prog,
        description="Wait for a pull request's checks and mergeability; optionally merge it.",
    )
    parser.add_argument("pr", help="PR number, branch or URL")
    add_github(parser, stalls=True)
    parser.add_argument("--merge", action="store_true", help="merge once ready")
    parser.add_argument(
        "--guard-update", metavar="SHA", help="only merge this tested Dependabot client pin update"
    )
    parser.add_argument("--method", choices=METHODS, default="squash", help="merge method")
    parser.add_argument(
        "--settle", type=float, default=SETTLE, help="seconds for checks to appear on each new head"
    )
    add_common(parser)
    args = parser.parse_args(argv)
    target = PullRequest(args, Api())
    handoff = False
    try:
        try:
            verdict, url, pull = target.watch(f"pr#{target.number}", args.pr)
            handoff = verdict.code == core.BEHIND
        finally:
            if target.turn:
                target.turn.finish(handoff)
    except (OSError, ValueError) as err:
        raise GhError(f"PR integration failed: {err}") from err
    return verdict, url, {"pull": pull, "merge": args.merge}


def run_job(job):
    return {
        "id": job.get("id"),
        "name": job.get("name") or "?",
        "status": (job.get("status") or "").upper(),
        "started": job.get("started_at"),
        "url": job.get("html_url"),
        "conclusion": job.get("conclusion") or "",
    }


class Run(Target):
    """`agent-wait run`: an Actions run, by id, as the run of a workflow for a ref, or the
    latest run."""

    kind = "run"

    def __init__(self, args, api):
        super().__init__(args, api)
        self.stall = Stall(args.queue_limit, args.stall_grace)
        self.limits = Limits(api, self.repo)

    def listing(self):
        """The runs path for the target, and what is waited for while it is empty."""
        target = self.args.target or ""
        workflow, sep, ref = target.rpartition("@") if "@" in target else (target, "", "")
        base = f"repos/{self.repo}/actions/"
        base += f"workflows/{urllib.parse.quote(workflow)}/runs" if workflow else "runs"
        if self.args.latest:
            query = f"?per_page=1&branch={urllib.parse.quote(ref)}" if sep else "?per_page=1"
            return base + query, f"no {workflow or 'workflow'} run{' on ' + ref if sep else ''}"
        if not sep or not workflow or not ref:
            raise GhError(f"expected a run id, workflow@ref or --latest, not {target!r}")
        sha = ref
        if not SHA.fullmatch(ref):
            sha = self.api.get(f"repos/{self.repo}/commits/{urllib.parse.quote(ref)}")["sha"]
        return f"{base}?per_page=1&head_sha={sha}", f"no {workflow} run for {sha[:12]} yet"

    def find(self, progress_label):
        """The run id, waiting up to --settle for a listed run to appear."""
        if (self.args.target or "").isdigit():
            return self.args.target
        path, waiting = self.listing()

        def check():
            runs = (self.api.get(path) or {}).get("workflow_runs") or []
            if runs:
                found = str(runs[0]["id"])
                return Seen(f"found run {found}", verdict=Verdict(core.OK, "FOUND", found))
            return Seen(waiting)

        watch = core.Watch("run-find", path, progress_label, path, timeout=self.args.settle)
        watch.heartbeat = self.args.heartbeat
        watch.progress = core.Progress(progress_label, self.args.heartbeat)
        verdict = watch.poll(check, core.gaps(self.args.interval))
        return verdict.advice if verdict and verdict.code == core.OK else None

    def check(self):
        self.data = self.api.get(f"repos/{self.repo}/actions/runs/{self.number}")
        data = self.api.get(f"repos/{self.repo}/actions/runs/{self.number}/jobs?per_page=100")
        jobs = [run_job(job) for job in (data or {}).get("jobs", [])]
        done = sum(1 for job in jobs if job["status"] == "COMPLETED")
        progress = f"{done}/{len(jobs)} jobs done"
        status = self.data.get("status") or ""
        if status == "completed":
            return Seen(f"completed; {progress}", verdict=self.verdict(jobs))
        path, sha = self.data.get("path", ""), self.data.get("head_sha", "")
        pending = [job for job in jobs if job["status"] != "COMPLETED"]
        if not pending:
            pending = [
                {"id": "run", "name": "the run", "status": status.upper(), "url": self.url()}
            ]
        text, key, stalled = pending_summary(
            pending, self.stall, lambda job: self.limits.minutes(job["name"], path, sha)
        )
        return Seen(f"{key}; {progress}", f"{text}; {progress}", stalled)

    def verdict(self, jobs):
        conclusion = self.data.get("conclusion") or ""
        if conclusion in RUN_PASSED:
            return Verdict(core.OK, "SUCCESS", f"{conclusion}; nothing more to do")
        if conclusion == "cancelled":
            return Verdict(core.CLOSED, "CANCELLED", "the run was cancelled; rerun it if needed")
        failed = sorted(job["name"] for job in jobs if job["conclusion"] not in RUN_PASSED | {""})
        return Verdict(
            core.FAILED,
            "FAILED",
            f"{conclusion}: {', '.join(failed) or 'see the run'}; `gh run view --log-failed`",
        )


def wait_run(argv, prog="agent-wait"):
    parser = argparse.ArgumentParser(prog=f"{prog} run", description="Wait for an Actions run.")
    parser.add_argument(
        "target",
        nargs="?",
        help="run id, workflow@ref (a branch, tag or sha), or with --latest "
        "a workflow, workflow@branch or nothing",
    )
    add_github(parser, stalls=True)
    parser.add_argument(
        "--latest", action="store_true", help="the newest run (of the workflow, on the branch)"
    )
    parser.add_argument("--settle", type=float, default=300, help="seconds for a run to appear")
    add_common(parser)
    args = parser.parse_args(argv)
    if not args.target and not args.latest:
        parser.error("give a run id or workflow@ref, or --latest")
    run = Run(args, Api())
    run.number = run.find(f"run {args.target or 'latest'}")
    if run.number is None:
        verdict = Verdict(core.TIMEOUT, "TIMEOUT", "no run appeared; check the workflow's on:")
        return verdict, args.target or "latest run", {}
    run.page = f"actions/runs/{run.number}"
    return run.watch(f"run {run.number}", args.target or "--latest")


class Baseline:
    """Items (comments, reviews) that already existed at the first poll; later ones are new."""

    def __init__(self, author=None):
        self.author = (author or "").lower()
        self.seen = None

    def new(self, items):
        ids = {item.get("id") for item in items}
        if self.seen is None:
            self.seen = ids
            return []
        fresh = [item for item in items if item.get("id") not in self.seen]
        if self.author:
            fresh = [
                item
                for item in fresh
                if ((item.get("user") or {}).get("login") or "").lower() == self.author
            ]
        return fresh


def since_query():
    stamp = datetime.datetime.fromtimestamp(core.wall() - SINCE_SLACK, datetime.timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def login(item):
    return (item.get("user") or {}).get("login") or "?"


class Issue(Target):
    """`agent-wait issue`: an issue (or PR) closed, commented on, labelled or assigned."""

    kind = "issue"

    def __init__(self, args, api):
        super().__init__(args, api, number=args.number)
        self.page = f"issues/{args.number}"
        self.comments = Baseline(args.author)
        self.since = since_query()
        until = args.until
        if until not in ("closed", "comment", "assigned") and not until.startswith("label:"):
            raise GhError(f"--until must be closed, comment, assigned or label:<name>, not {until}")

    def check(self):
        base = f"repos/{self.repo}/issues/{self.args.number}"
        self.data = self.api.get(base)
        until, closed = self.args.until, self.data.get("state") == "closed"
        state = f"{self.data.get('state')}, {self.data.get('comments', 0)} comments"
        if until == "closed":
            reason = self.data.get("state_reason") or "closed"
            verdict = (
                Verdict(core.OK, "CLOSED", f"{reason}; nothing more to do") if closed else None
            )
            return Seen(state, verdict=verdict)
        if until == "comment":
            fresh = self.comments.new(
                self.api.get(f"{base}/comments?per_page=100&since={self.since}") or []
            )
            if fresh:
                last = fresh[-1]
                advice = f"by {login(last)}: {last.get('html_url')}; read it and act on it"
                return Seen(state, verdict=Verdict(core.OK, "COMMENTED", advice))
        elif until == "assigned":
            names = [a.get("login") for a in self.data.get("assignees") or []]
            if names:
                return Seen(state, verdict=Verdict(core.OK, "ASSIGNED", ", ".join(names)))
        else:
            wanted = until.partition(":")[2].lower()
            labels = [label.get("name", "") for label in self.data.get("labels") or []]
            if wanted in (name.lower() for name in labels):
                return Seen(state, verdict=Verdict(core.OK, "LABELED", f"labelled {wanted}"))
        if closed:
            return Seen(
                state,
                verdict=Verdict(
                    core.CLOSED, "CLOSED", f"closed before {until}; nothing to wait for"
                ),
            )
        return Seen(f"{state}; waiting for {until}")


def parse_people(argv, prog, description, target, until):
    """The arguments of a kind that waits for people (issue, review): the target, --until
    and --from."""
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument(target)
    add_github(parser)
    parser.add_argument("--until", **until)
    parser.add_argument("--from", dest="author", help="only a comment or review by this login")
    add_common(parser, timeout=86400)
    return parser.parse_args(argv)


def wait_issue(argv, prog="agent-wait"):
    args = parse_people(
        argv,
        f"{prog} issue",
        "Wait for an issue to close, get a comment, a label or an assignee.",
        "number",
        {"default": "closed", "help": "closed (default), comment, assigned or label:<name>"},
    )
    issue = Issue(args, Api())
    return issue.watch(f"issue#{args.number}", args.number, until=args.until)


def decision(reviews):
    """APPROVED or CHANGES_REQUESTED from each reviewer's latest deciding review, else None."""
    latest = {}
    for review in reviews:
        if review.get("state") in DECISIONS:
            latest[login(review)] = review["state"]
    states = set(latest.values())
    if "CHANGES_REQUESTED" in states:
        return "CHANGES_REQUESTED"
    return "APPROVED" if "APPROVED" in states else None


class Review(Target):
    """`agent-wait review`: a PR approved, changes requested, or a new review or comment."""

    kind = "review"
    WANTED = {"approved": "APPROVED", "changes": "CHANGES_REQUESTED"}

    def __init__(self, args, api):
        super().__init__(args, api, *locate_pull(args, api))
        self.page = f"pull/{self.number}"
        self.reviews = Baseline(args.author)
        self.comments = Baseline(args.author)
        self.notes = Baseline(args.author)
        self.since = since_query()

    def check(self):
        base = f"repos/{self.repo}/pulls/{self.number}"
        self.data = self.api.get(base)
        reviews = self.api.get(f"{base}/reviews?per_page=100") or []
        fresh = self.reviews.new(reviews)
        state = f"{len(reviews)} reviews, decision {(decision(reviews) or 'none').lower()}"
        until = self.args.until
        if until == "comment":
            issue = f"repos/{self.repo}/issues/{self.number}"
            fresh += self.comments.new(
                self.api.get(f"{issue}/comments?per_page=100&since={self.since}") or []
            )
            fresh += self.notes.new(
                self.api.get(f"{base}/comments?per_page=100&since={self.since}") or []
            )
            if fresh:
                last = fresh[-1]
                advice = f"by {login(last)}: {last.get('html_url')}; read it and act on it"
                return Seen(state, verdict=Verdict(core.OK, "REVIEWED", advice))
        else:
            wanted = self.WANTED[until]
            other = ({"APPROVED", "CHANGES_REQUESTED"} - {wanted}).pop()
            if until == "approved" and decision(reviews) == wanted:
                return Seen(
                    state, verdict=Verdict(core.OK, wanted, "approved; nothing to wait for")
                )
            for review in fresh:
                if review.get("state") == wanted:
                    advice = f"by {login(review)}: {review.get('html_url')}"
                    return Seen(state, verdict=Verdict(core.OK, wanted, advice))
                if review.get("state") == other:
                    advice = f"by {login(review)} instead: {review.get('html_url')}; read it"
                    return Seen(state, verdict=Verdict(core.FAILED, other, advice))
        if self.data.get("merged") or self.data.get("state") == "closed":
            outcome = "MERGED" if self.data.get("merged") else "CLOSED"
            advice = f"{outcome.lower()} before a review came; nothing to wait for"
            return Seen(state, verdict=Verdict(core.CLOSED, outcome, advice))
        return Seen(f"{state}; waiting for {until}")


def wait_review(argv, prog="agent-wait"):
    args = parse_people(
        argv,
        f"{prog} review",
        "Wait for a review or a comment on a pull request (by number, URL or branch).",
        "pr",
        {
            "choices": ("approved", "changes", "comment"),
            "default": "comment",
            "help": "approved, changes (requested) or comment (a new review or comment; default)",
        },
    )
    review = Review(args, Api())
    return review.watch(f"review#{review.number}", args.pr, until=args.until)


class Release(Target):
    """`agent-wait release`: a release published (not a draft) with its named assets."""

    kind = "release"

    def __init__(self, args, api):
        super().__init__(args, api, number=args.tag)
        self.page = f"releases/tag/{args.tag}"

    def check(self):
        tag = urllib.parse.quote(self.args.tag)
        self.data = self.api.get(f"repos/{self.repo}/releases/tags/{tag}", True) or {}
        if not self.data:
            return Seen(f"no release {self.args.tag} yet")
        if self.data.get("draft"):
            return Seen("draft")
        uploaded = [
            a.get("name", "")
            for a in self.data.get("assets") or []
            if a.get("state", "uploaded") == "uploaded"
        ]
        missing = [g for g in self.args.asset if not fnmatch.filter(uploaded, g)]
        found = len(self.args.asset) - len(missing)
        if missing:
            return Seen(
                f"published; assets {found}/{len(self.args.asset)}, missing {', '.join(missing)}"
            )
        advice = f"published with {len(uploaded)} assets"
        return Seen("published", verdict=Verdict(core.OK, "PUBLISHED", advice))


def wait_release(argv, prog="agent-wait"):
    parser = argparse.ArgumentParser(
        prog=f"{prog} release", description="Wait for a GitHub release and its assets."
    )
    parser.add_argument("tag")
    add_github(parser)
    parser.add_argument(
        "--asset", action="append", default=[], help="glob an uploaded asset must match"
    )
    add_common(parser)
    args = parser.parse_args(argv)
    release = Release(args, Api())
    return release.watch(f"release {args.tag}", args.tag)
