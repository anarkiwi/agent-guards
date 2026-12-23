"""Warn when GitHub refused to start a PR job for billing reasons."""

import json
import subprocess
import sys
import time

import tool_policy


def blocked(repo):
    deadline = time.monotonic() + 6

    def get(path):
        return json.loads(
            subprocess.check_output(
                ["gh", "api", "--hostname", "github.com", f"repos/{repo}/{path}"],
                stderr=subprocess.DEVNULL,
                timeout=deadline - time.monotonic(),
            )
        )

    runs = get("actions/runs?event=pull_request&status=completed&per_page=1")
    for run in runs["workflow_runs"]:
        if run["conclusion"] != "failure":
            continue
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


def billing_failure(message):
    text = (message or "").lower()
    return "job was not started" in text and any(
        phrase in text for phrase in ("spending limit", "payments have failed", "billing", "budget")
    )


def advise(remote):
    repo = tool_policy.repository(".", remote)
    if not repo:
        return
    try:
        url = blocked(repo)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return
    if url:
        print(
            f"WARNING: GitHub Actions reported a billing or CI budget block at {url}. "
            "Run agent-wait cmd -- agent-ci and offer to merge on green local CI. "
            "Ask for explicit approval before merging without green hosted checks.",
            file=sys.stderr,
        )
