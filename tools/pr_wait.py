#!/usr/bin/python3
"""Wait for a GitHub pull request's checks, optionally merge it, and exit saying what happened.
Exit codes: 0 merged or ready, 1 error, 2 checks failed, 3 merge conflict, 4 behind base,
5 blocked, 6 closed, 7 timeout, 8 another pr-wait already watches this PR.
The last line printed is `pr-wait: <OUTCOME>: <url>: <what to do next>`."""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time

OK = 0
ERROR = 1
CHECKS_FAILED = 2
CONFLICT = 3
BEHIND = 4
BLOCKED = 5
CLOSED = 6
TIMEOUT = 7
ALREADY_WATCHING = 8

FIELDS = "number,url,state,mergeable,mergeStateStatus,headRefOid,statusCheckRollup"
HEARTBEAT = 300
FAILED_CONCLUSIONS = frozenset(
    {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
)
FAILED_STATES = frozenset({"FAILURE", "ERROR"})
PENDING_STATES = frozenset({"PENDING", "EXPECTED"})
BLOCKED_STATES = frozenset({"BLOCKED", "DRAFT"})
METHODS = ("squash", "merge", "rebase")

EPILOG = """exit codes:
  0  merged, or ready to merge without --merge
  1  error running gh, or the merge command failed
  2  a check failed
  3  merge conflict with the base branch
  4  branch is behind its base and the repo requires it up to date
  5  blocked by something other than checks (review, draft, ...)
  6  PR is closed
  7  timed out
  8  another pr-wait already watches this PR"""

clock = time.monotonic
sleep = time.sleep


class GhError(Exception):
    """A gh command exited non-zero; the message is its stderr."""


def gh(args):
    """Run gh with args and return the CompletedProcess."""
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=False)


def view(pr, repo):
    args = ["pr", "view", pr] + (["-R", repo] if repo else []) + ["--json", FIELDS]
    proc = gh(args)
    if proc.returncode:
        raise GhError(proc.stderr.strip())
    return json.loads(proc.stdout)


def classify(item):
    """Return "pending", "failed" or "passed" for one statusCheckRollup item."""
    if "state" in item and "status" not in item:
        state = (item.get("state") or "").upper()
        if state in PENDING_STATES:
            return "pending"
        return "failed" if state in FAILED_STATES else "passed"
    if (item.get("status") or "").upper() != "COMPLETED":
        return "pending"
    return "failed" if (item.get("conclusion") or "").upper() in FAILED_CONCLUSIONS else "passed"


def tally(status):
    """Return ({"passed"|"failed"|"pending": count}, sorted failed check names)."""
    counts = {"passed": 0, "failed": 0, "pending": 0}
    failed = []
    for item in status.get("statusCheckRollup") or []:
        kind = classify(item)
        counts[kind] += 1
        if kind == "failed":
            failed.append(item.get("name") or item.get("context") or "?")
    return counts, sorted(failed)


def summary(status, counts):
    total = sum(counts.values())
    return (
        f"checks {total - counts['pending']}/{total} passed={counts['passed']} "
        f"failed={counts['failed']} pending={counts['pending']} "
        f"mergeable={status.get('mergeable')} state={status.get('mergeStateStatus')}"
    )


def elapsed(seconds):
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def decide(status, counts, failed, age, settle):  # pylint: disable=too-many-return-statements
    """Return (exit code, outcome, advice) for a final state, or None to keep waiting."""
    merge_state = status.get("mergeStateStatus")
    if status.get("state") == "MERGED":
        return OK, "MERGED", "merged; nothing more to do"
    if status.get("state") == "CLOSED":
        return CLOSED, "CLOSED", "PR is closed without merging; reopen it to continue"
    if status.get("mergeable") == "CONFLICTING" or merge_state == "DIRTY":
        return (
            CONFLICT,
            "CONFLICT",
            "has merge conflicts with its base; rebase onto the base branch, resolve, "
            "force-push, then run pr-wait again",
        )
    if failed:
        return (
            CHECKS_FAILED,
            "CHECKS_FAILED",
            f"failed checks: {', '.join(failed)}; fix and push, then run pr-wait again",
        )
    total = sum(counts.values())
    if (
        counts["pending"]
        or status.get("mergeable") == "UNKNOWN"
        or merge_state == "UNKNOWN"
        or (not total and age < settle)
    ):
        return None
    if merge_state == "BEHIND":
        return (
            BEHIND,
            "BEHIND",
            "base moved and the repo requires an up-to-date branch; run "
            "`gh pr update-branch` or rebase and force-push, then run pr-wait again",
        )
    if merge_state in BLOCKED_STATES:
        return (
            BLOCKED,
            "BLOCKED",
            f"checks green but mergeStateStatus={merge_state}; resolve the requirement "
            "(review, draft, ...) then run pr-wait again",
        )
    return OK, "READY", "ready to merge"


def lock_key(url):
    """Return owner-repo-number from a PR url."""
    parts = url.rstrip("/").split("/")
    return f"{parts[-4]}-{parts[-3]}-{parts[-1]}"


def acquire(key, owner="pr-wait"):
    """Return the open lock file for key, or the pid string of the holder if held."""
    directory = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", owner)
    os.makedirs(directory, exist_ok=True)
    handle = open(  # pylint: disable=consider-using-with
        os.path.join(directory, f"{key}.lock"), "a+", encoding="utf-8"
    )
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.seek(0)
        holder = handle.read().strip() or "?"
        handle.close()
        return holder
    handle.truncate(0)
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def parse_args(argv, prog="pr-wait"):
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Wait for a GitHub PR to become mergeable, and optionally merge it.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-R", "--repo", help="OWNER/REPO, passed to gh")
    parser.add_argument("--merge", action="store_true", help="merge once ready")
    parser.add_argument("--method", choices=METHODS, default="squash", help="merge method")
    parser.add_argument("--timeout", type=float, default=3600, help="seconds before giving up")
    parser.add_argument("--interval", type=float, default=30, help="seconds between polls")
    parser.add_argument(
        "--settle", type=float, default=120, help="seconds to wait for checks to appear"
    )
    parser.add_argument("pr", help="PR number, branch or URL")
    return parser.parse_args(argv)


def log(message):
    print(message, flush=True)


def finish(code, outcome, url, advice):
    log(f"pr-wait: {outcome}: {url}: {advice}")
    return code


def watch(args, status, start):
    """Poll until the PR reaches a final state; return the exit code."""
    head, last, logged_at, merged_head, polls = status.get("headRefOid"), None, None, None, 0
    while True:
        polls += 1
        age = clock() - start
        if status.get("headRefOid") != head:
            log(f"[{elapsed(age)}] head moved {head} -> {status.get('headRefOid')}")
            head = status.get("headRefOid")
        counts, failed = tally(status)
        line = summary(status, counts)
        if line != last or age - logged_at >= HEARTBEAT:
            log(f"[{elapsed(age)}] #{polls} {line}")
            last, logged_at = line, age
        verdict = decide(status, counts, failed, age, args.settle)
        if verdict and verdict[1] == "READY" and args.merge:
            if merged_head != head:
                merged_head = head
                proc = gh(
                    ["pr", "merge", status["url"], f"--{args.method}", "--delete-branch"]
                    + ["--match-head-commit", head]
                )
                status = view(args.pr, args.repo)
                if proc.returncode and status.get("state") != "MERGED":
                    if status.get("headRefOid") == head:
                        print(proc.stderr.strip(), file=sys.stderr, flush=True)
                        return finish(ERROR, "MERGE_FAILED", status["url"], "gh pr merge failed")
                continue
            verdict = None
        if verdict:
            return finish(*verdict[:2], status["url"], verdict[2])
        if age >= args.timeout:
            return finish(
                TIMEOUT, "TIMEOUT", status["url"], f"gave up after {elapsed(age)}; last {line}"
            )
        sleep(args.interval)
        status = view(args.pr, args.repo)


def main(argv=None):
    return run(parse_args(argv))


def run(args):
    """Wait for the PR args name, as main does once its arguments are parsed."""
    start = clock()
    try:
        status = view(args.pr, args.repo)
        lock = acquire(lock_key(status["url"]))
        if isinstance(lock, str):
            return finish(
                ALREADY_WATCHING,
                "ALREADY_WATCHING",
                status["url"],
                f"already watching {status['url']} (pid {lock}); wait for that one to exit",
            )
        with lock:
            return watch(args, status, start)
    except GhError as err:
        print(err, file=sys.stderr, flush=True)
        return finish(ERROR, "ERROR", args.pr, "gh failed; see the error above")


if __name__ == "__main__":
    sys.exit(main())
