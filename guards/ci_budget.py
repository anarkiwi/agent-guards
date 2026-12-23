"""Share GitHub Actions queue and billing evidence across worktrees."""

from datetime import datetime
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import time

import commits
import tool_policy
import waiters

CACHE_SECONDS = 60
UNAVAILABLE = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError)
FALLBACK = (
    "Run agent-wait cmd -- agent-ci and offer to merge on green local CI. "
    "Ask for explicit approval before merging without green hosted checks."
)


def billing_failure(message):
    text = (message or "").lower()
    return "job was not started" in text and any(
        phrase in text for phrase in ("spending limit", "payments have failed", "billing", "budget")
    )


def billing(get, runs):
    run = next(
        (r for r in runs if r["status"] == "completed" and r["event"] == "pull_request"), None
    )
    if not run or run["conclusion"] != "failure":
        return None
    checks = get(f"check-suites/{run['check_suite_id']}/check-runs?status=completed")
    for check in checks["check_runs"]:
        if check["conclusion"] != "failure":
            continue
        output = check["output"]
        if billing_failure(output.get("summary")):
            return run["html_url"]
        if output["annotations_count"]:
            annotations = get(f"check-runs/{check['id']}/annotations")
            if any(billing_failure(item["message"]) for item in annotations):
                return run["html_url"]
    return None


def epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def pool(job):
    return frozenset(label.lower() for label in job["labels"])


def overdue(get, runs, run, job):
    """Compare the oldest unassigned job with its workflow's last successful run."""
    created = epoch(job["created_at"])
    age = time.time() - created
    if age <= waiters.QUEUE_LIMIT:
        return False
    for previous in runs:
        if previous["workflow_id"] != run["workflow_id"] or previous["conclusion"] != "success":
            continue
        history = get(f"actions/runs/{previous['id']}/jobs?per_page=100")
        for past in history["jobs"]:
            if past.get("runner_id") and (not job["labels"] or pool(past) == pool(job)):
                started = epoch(past["started_at"])
                if started >= created or started - epoch(past["created_at"]) >= age:
                    return False
        break
    return True


def queue(get, runs, state):
    pending = state["pending"]
    waiting = [r for r in runs if r["status"] in ("queued", "requested")]
    for run in waiting:
        pending[run["head_branch"]] = run["html_url"]
    candidates = [r for r in runs if r["status"] == "in_progress"]
    if waiting:
        candidates.append(min(waiting, key=lambda r: r["created_at"]))
    oldest = None
    busy = False
    latest_start = 0.0
    for run in candidates:
        data = get(f"actions/runs/{run['id']}/jobs?per_page=100")
        busy |= data["total_count"] > len(data["jobs"])
        jobs = data["jobs"]
        if not jobs and run["status"] == "queued" and run["run_attempt"] == 1:
            jobs = [{"status": "queued", "labels": [], "created_at": run["created_at"]}]
        for job in jobs:
            if job.get("runner_id"):
                busy |= job["status"] == "in_progress"
                if job.get("started_at"):
                    latest_start = max(latest_start, epoch(job["started_at"]))
            if job["status"] == "queued" and not job.get("runner_id"):
                pending[run["head_branch"]] = run["html_url"]
                if not oldest or job["created_at"] < oldest[1]["created_at"]:
                    oldest = run, job
    if (
        oldest
        and not busy
        and latest_start < epoch(oldest[1]["created_at"])
        and overdue(get, runs, *oldest)
    ):
        state["stalled"] = oldest[0]["html_url"]


def inspect_ci(repo):
    deadline = time.monotonic() + 6
    requests = 8

    def get(path):
        nonlocal requests
        if not requests or time.monotonic() >= deadline:
            raise TimeoutError
        requests -= 1
        return json.loads(
            subprocess.check_output(
                ["gh", "api", "--hostname", "github.com", f"repos/{repo}/{path}"],
                stderr=subprocess.DEVNULL,
                timeout=deadline - time.monotonic(),
            )
        )

    state = {"pending": {}}
    try:
        runs = [
            run
            for run in get("actions/runs?per_page=100")["workflow_runs"]
            if run["event"] in ("push", "pull_request")
            and (run.get("head_repository") or {}).get("full_name", "").lower() == repo
        ]
        queue(get, runs, state)
        state["billing"] = billing(get, runs)
    except UNAVAILABLE:
        state["unknown"] = True
    return state


def snapshot(repo):
    common = commits.git(".", "rev-parse", "--git-common-dir", text=True)
    folder = Path(common.strip()) / "agent-guards" / "ci"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (repo.replace("/", "@") + ".json")).open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        try:
            state = json.load(handle)
            if 0 <= time.time() - state["at"] < CACHE_SECONDS and isinstance(
                state["pending"], dict
            ):
                return state
        except (ValueError, KeyError, TypeError):
            pass
        state = inspect_ci(repo)
        state["at"] = time.time()
        handle.truncate(0)
        json.dump(state, handle)
        return state


def admit(remote, branches):
    repo = tool_policy.repository(".", remote)
    if not repo:
        return True
    try:
        state = snapshot(repo)
    except UNAVAILABLE:
        state = {"unknown": True, "pending": {}}
    if state.get("unknown"):
        print("WARNING: GitHub Actions health information is incomplete.", file=sys.stderr)
    if state.get("billing"):
        print(
            f"WARNING: GitHub Actions reported a billing or CI budget block at {state['billing']}. "
            + FALLBACK,
            file=sys.stderr,
        )
    if state.get("stalled"):
        print(
            f"Push deferred: suspected CI stall at {state['stalled']}. Keep commits local. "
            + FALLBACK,
            file=sys.stderr,
        )
        return False
    pending = state["pending"]
    for branch in branches:
        if branch in pending:
            print(
                f"Push deferred: {branch} already has queued CI at {pending[branch]}. "
                "Wait for a runner before pushing again.",
                file=sys.stderr,
            )
            return False
    if pending:
        print(
            f"WARNING: CI queued on {len(pending)} other branches. Batch changes.", file=sys.stderr
        )
    return True
