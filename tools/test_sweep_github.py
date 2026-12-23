"""Merge decisions against scripted GitHub and Git responses."""

import pytest

import sweep_github as github

HEAD = "a" * 40
MAIN = "b" * 40
NAME = "org/tool"
BRANCH = "feature/test"
PR = {
    "number": 3,
    "state": "MERGED",
    "baseRefName": "main",
    "headRepository": {"nameWithOwner": NAME},
    "headRefOid": HEAD,
    "mergedAt": "2024-01-02T00:00:00Z",
}


@pytest.fixture(name="snapshot")
def snapshot_fixture(monkeypatch):
    monkeypatch.setattr(
        github.prune, "worktrees", lambda _: [{}, {"branch": "refs/heads/" + BRANCH}]
    )

    def git(_, cmd, *_args, **_kwargs):
        if cmd == "remote":
            return True, "git@github.com:org/tool.git", ""
        if cmd == "reflog":
            return True, HEAD + "\n" + MAIN, ""
        return False, "", ""

    monkeypatch.setattr(github.prune, "git", git)
    return {
        "nameWithOwner": NAME,
        "defaultBranchRef": {"name": "main", "target": {"oid": MAIN}},
        "r0": None,
        "o0": {"totalCount": 0},
        "p0": {"nodes": [PR]},
    }


def _graphql(snapshot):
    return ["api", "--hostname", "github.com", "graphql"], [
        {"json": {"data": {"repository": snapshot}}}
    ]


def test_snapshot_shared(gh, snapshot, tmp_path):
    gh.script(_graphql(snapshot))
    check = github.checker(tmp_path, 24)
    assert check(BRANCH, HEAD) is None
    assert check(BRANCH, "").startswith("verification failed")
    assert check("main", HEAD) == "default branch"
    assert check("unknown", HEAD).startswith("verification failed")
    assert "different tip" in check(BRANCH, MAIN)
    assert len(gh.calls()) == 1
    assert 'headRefName:"feature/test"' in gh.calls()[0][-1]


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"state": "CLOSED"}, "closed"),
        ({"headRepository": {"nameWithOwner": "fork/tool"}}, "another repository"),
        ({"mergedAt": "2999-01-01T00:00:00Z"}, "recently merged"),
        ({"baseRefName": "other"}, "another branch"),
        ({"mergedAt": None}, "verification failed"),
    ],
)
def test_pr_evidence(gh, snapshot, tmp_path, changes, reason):
    snapshot["p0"]["nodes"] = [{**PR, **changes}]
    gh.script(_graphql(snapshot))
    assert reason in github.checker(tmp_path, 24)(BRANCH, HEAD)


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"r0": {"target": {"oid": MAIN}}}, "remote tip mismatch"),
        ({"o0": {"totalCount": 1}}, "open PR"),
        ({"p0": {"nodes": None}}, "verification failed"),
        ({"nameWithOwner": "someone/else"}, "verification failed"),
        ({"defaultBranchRef": {"name": "main", "target": {"oid": "oops"}}}, "verification failed"),
    ],
)
def test_conflicts(gh, snapshot, tmp_path, changes, reason):
    gh.script(_graphql({**snapshot, **changes}))
    assert reason in github.checker(tmp_path, 24)(BRANCH, HEAD)


@pytest.mark.parametrize(
    "response,reason",
    [
        ({"json": {"status": "ahead"}}, "ancestor"),
        ({"json": {"status": "diverged"}}, "unmerged"),
        ({"rc": 1, "stderr": "HTTP 404"}, "unverified local branch"),
        ({"rc": 1, "stderr": "rate limited"}, "verification failed"),
    ],
)
def test_remote_ancestry(gh, snapshot, tmp_path, response, reason):
    snapshot["p0"]["nodes"] = []
    path = f"repos/{NAME}/compare/{HEAD}...{MAIN}?per_page=1"
    gh.script(_graphql(snapshot), (path, [response]))
    assert reason in github.checker(tmp_path, 24)(BRANCH, HEAD)


def test_local_ancestry(tmp_path, monkeypatch, gh, snapshot):
    snapshot["p0"]["nodes"] = []
    gh.script(_graphql(snapshot))
    check = github.checker(tmp_path, 24)
    for log, merged, reason in [
        (HEAD, True, "no evidence"),
        (HEAD + "\n" + MAIN, True, "ancestor"),
        (HEAD + "\n" + MAIN, False, "unmerged"),
    ]:

        def git(_, cmd, *_args, entries=log, match=merged, **_kwargs):
            return cmd != "merge-base" or match, entries, ""

        monkeypatch.setattr(github.prune, "git", git)
        assert reason in check(BRANCH, HEAD)


def test_bad_origin(monkeypatch, tmp_path):
    monkeypatch.setattr(github.prune, "git", lambda *_: (True, "git@elsewhere:org/tool", ""))
    assert github.checker(tmp_path, 24)(BRANCH, HEAD).startswith("verification failed")
