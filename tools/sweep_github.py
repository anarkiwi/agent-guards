"""Read-only GitHub merge evidence for a single worktree sweep."""

import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import worktree_prune as prune

_ORIGIN = re.compile(
    r"(?:git@github\.com:|(?:https://|ssh://git@)github\.com/)([\w.-]+)/([\w.-]+?)(?:\.git)?/?"
)
_SHA = re.compile("[0-9a-f]{40}")
_ERRORS = (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError)


def _api(endpoint, *args):
    proc = subprocess.run(
        ["gh", "api", "--hostname", "github.com", endpoint, *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode:
        if endpoint.startswith("repos/") and "HTTP 404" in proc.stderr:
            return {}
        raise ValueError("GitHub API failed")
    return json.loads(proc.stdout)


def _snapshot(repo):
    ok, url, _ = prune.git(repo, "remote", "get-url", "origin")
    origin = _ORIGIN.fullmatch(url)
    if not ok or not origin:
        raise ValueError("unsupported origin")
    owner, name = origin.groups()
    branches = [
        w["branch"].removeprefix("refs/heads/") for w in prune.worktrees(repo)[1:] if "branch" in w
    ]
    query = [
        f'query{{repository(owner:"{owner}",name:"{name}"){{nameWithOwner '
        "defaultBranchRef{name target{oid}}"
    ]
    for i, branch in enumerate(branches):
        ref = json.dumps("refs/heads/" + branch)
        arg = json.dumps(branch)
        query.append(
            f"r{i}:ref(qualifiedName:{ref}){{target{{oid}}}} "
            f"o{i}:pullRequests(headRefName:{arg},states:[OPEN],first:1){{totalCount}} "
            f"p{i}:pullRequests(headRefName:{arg},first:1,"
            "orderBy:{field:CREATED_AT,direction:DESC})"
            "{nodes{number state headRefOid baseRefName headRepository{nameWithOwner} mergedAt}}"
        )
    result = _api("graphql", "-f", "query=" + " ".join(query) + "}}")
    data = result["data"]["repository"]
    if result.get("errors") or data["nameWithOwner"].lower() != f"{owner}/{name}".lower():
        raise ValueError("invalid GitHub response")
    return data, {b: i for i, b in enumerate(branches)}


def _ancestor(repo, name, branch, head, default):
    """Require positive reflog and ancestry evidence for branches without a PR."""
    ok, log, _ = prune.git(repo, "reflog", "show", "--format=%H", "refs/heads/" + branch)
    if not ok or len(set(log.split())) < 2:
        return "no evidence of branch advancement"
    ok, _, _ = prune.git(
        repo,
        "merge-base",
        "--is-ancestor",
        head,
        default,
        env={"GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"},
    )
    if ok:
        return "ancestor"
    if prune.git(repo, "cat-file", "-e", default, env={"GIT_NO_LAZY_FETCH": "1"})[0]:
        return "unmerged"
    status = _api(f"repos/{name}/compare/{head}...{default}?per_page=1").get("status")
    if status in ("ahead", "identical"):
        return "ancestor"
    return "unmerged" if status else "unverified local branch"


def _pull(pr, data, head, cutoff):
    label = f"PR #{pr['number']}"
    if pr["state"] != "MERGED":
        return f"{label} {pr['state'].lower()}"
    if pr["headRefOid"] != head:
        return f"{label} merged a different tip"
    if pr["baseRefName"] != data["defaultBranchRef"]["name"]:
        return f"{label} merged into another branch"
    if pr["headRepository"]["nameWithOwner"] != data["nameWithOwner"]:
        return f"{label} from another repository"
    if datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00")) > cutoff:
        return f"{label} recently merged"
    return None


def checker(repo: Path, age_hours: int):
    """Return None for a proven mature PR, 'ancestor' for separate aging, else a reason."""
    try:
        data, indexes = _snapshot(repo)
        default = data["defaultBranchRef"]
        tip = default["target"]["oid"]
        if not _SHA.fullmatch(tip):
            raise ValueError("invalid default tip")
    except _ERRORS:
        return lambda branch, head: "verification failed: GitHub snapshot"
    cutoff = datetime.now(timezone.utc) - timedelta(hours=age_hours)

    def check(branch, head):
        try:
            if branch == default["name"]:
                return "default branch"
            i = indexes[branch]
            if not _SHA.fullmatch(head):
                raise ValueError("invalid local tip")
            if data[f"o{i}"]["totalCount"] != 0:
                return "open PR"
            ref = data[f"r{i}"]
            if ref is not None and ref["target"]["oid"] != head:
                return "remote tip mismatch"
            pulls = data[f"p{i}"]["nodes"]
            if not isinstance(pulls, list):
                raise ValueError("invalid pull request response")
            if pulls:
                return _pull(pulls[0], data, head, cutoff)
            return _ancestor(repo, data["nameWithOwner"], branch, head, tip)
        except _ERRORS:
            return "verification failed: branch evidence"

    return check
