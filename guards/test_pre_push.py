"""Run the push guard against real outgoing commits and a local Cargo workspace."""

import pytest

import pre_push
from hooktest import git, own_hook, sh, stage

ZERO = "0" * 40


def commit(repo, path, content):
    stage(repo, path, content)
    git(repo, "commit", "-qm", "test")
    return sh("git rev-parse HEAD", repo).stdout.strip()


def update(tip, old=ZERO, dest="refs/heads/main"):
    return f"HEAD {tip} {dest} {old}\n".encode()


@pytest.fixture(name="workspace")
def workspace_fixture(repo, monkeypatch):
    monkeypatch.chdir(repo)
    (repo / "lib/src").mkdir(parents=True)
    stage(repo, "Cargo.toml", '[workspace]\nmembers = ["lib"]\nresolver = "2"\n')
    stage(repo, "lib/Cargo.toml", '[package]\nname="testlib"\nversion="1.0.0"\nedition="2021"\n')
    return repo


def test_outgoing_tree(workspace, capfd):
    good = commit(workspace, "lib/src/lib.rs", "pub fn ok() {}\n")
    bad = commit(workspace, "lib/src/lib.rs", "pub fn broken() {\n    missing();\n}\n")
    stage(workspace, "lib/src/lib.rs", "pub fn ok() {}\n")
    assert pre_push.main(["origin"], update(bad, good)) == 1
    assert "missing" in capfd.readouterr().err
    assert pre_push.main(["origin"], update(good)) == 0
    assert sh("git diff --cached --name-only", workspace).stdout == "lib/src/lib.rs\n"
    assert not (workspace / "Cargo.lock").exists()


def test_new_branch_and_chaining(workspace, monkeypatch):
    base = commit(workspace, "lib/src/lib.rs", "pub fn broken() { missing(); }\n")
    git(workspace, "fetch", ".", "main:refs/remotes/origin/main")
    docs = commit(workspace, "README", "notes")
    data = update(docs) + update(ZERO, base) + update(base, dest="refs/tags/v1")
    own_hook(workspace, 'cat >updates; test "$1" = origin && exit 7', "pre-push")
    monkeypatch.setattr(pre_push, "validate", lambda *_: pytest.fail("unexpected build"))
    assert pre_push.main(["origin", "url"], data) == 7
    assert (workspace / "updates").read_bytes() == data


def test_admission_uses_destination_branches(workspace, monkeypatch):
    tip = commit(workspace, "README", "notes")
    ignored = update(ZERO, tip, "refs/heads/removed") + update(tip, dest="refs/tags/v1")
    data = ignored + update(tip) + update(tip, dest="refs/heads/team/topic")
    calls = []

    def defer(remote, branches):
        calls.append((remote, branches))
        return False

    monkeypatch.setattr(pre_push.ci_budget, "admit", defer)
    own_hook(workspace, "exit 7", "pre-push")
    assert pre_push.main(["origin", "url"], ignored) == 7
    assert pre_push.main(["origin", "url"], data) == 1
    assert calls == [("url", {"main", "team/topic"})]


def test_changes_and_multiple_refs(workspace):
    base = commit(workspace, "lib/src/lib.rs", "pub fn ok() {}\n")
    git(workspace, "fetch", ".", "main:refs/remotes/origin/main")
    (workspace / ".cargo").mkdir()
    stage(workspace, ".cargo/config.toml", "")
    git(workspace, "rm", "lib/src/lib.rs")
    tip = commit(workspace, "rust-toolchain.toml", "")
    plan, branches = pre_push.updates(update(tip), "origin")
    assert (plan, branches) == pre_push.updates(update(tip) + update(tip, base), "origin")
    assert list(plan) == [tip]
    assert {str(p) for p in plan[tip].files} == {
        ".cargo/config.toml",
        "lib/src/lib.rs",
        "rust-toolchain.toml",
    }


def test_real_push_rejected(stack, tmp_path):
    destination = tmp_path / "remote"
    git(stack, "init", "--bare", str(destination))
    git(stack, "remote", "add", "origin", str(destination))
    stage(stack, "Cargo.toml", '[package]\nname="p"\nversion="1.0.0"\n')
    (stack / "src").mkdir()
    commit(stack, "src/lib.rs", "pub fn ok() {}\n")
    result = sh("git push origin main", stack)
    assert result.returncode == 0, result.stderr
    commit(stack, "src/lib.rs", "pub fn f() {\n    undefined();\n}\n")
    result = sh("git push origin main", stack)
    assert result.returncode != 0
    assert "pre-push failed" in result.stderr


def test_pylint_snapshot(workspace, capfd):
    base = commit(workspace, "README", "base")
    (workspace / ".github/workflows").mkdir(parents=True)
    stage(
        workspace,
        ".github/workflows/test.yml",
        """
jobs:
  lint:
    steps:
      - working-directory: lib
        run: pylint .
""",
    )
    stage(workspace, "other.py", "print(missing)\n")
    good = commit(workspace, "lib/example.py", '"""Module."""\n')
    bad = commit(workspace, "lib/example.py", '"""Module."""\nprint(missing)\n')
    stage(workspace, "lib/example.py", '"""Module."""\n')
    assert pre_push.main(["origin"], update(bad, good)) == 1
    out, err = capfd.readouterr()
    assert "undefined-variable" in out
    assert "cargo" not in err
    assert pre_push.main(["origin"], update(good, base)) == 0
    git(workspace, "rm", "-f", "lib/example.py")
    deleted = commit(workspace, "other.py", "print(other_missing)\n")
    assert pre_push.main(["origin"], update(deleted, bad)) == 0


def test_pylint_version(repo, monkeypatch, capfd):
    monkeypatch.chdir(repo)
    (repo / ".github/workflows").mkdir(parents=True)
    stage(
        repo,
        ".github/workflows/test.yml",
        """
jobs:
  lint:
    steps:
      - run: pip install pylint==1.2.3
      - run: pylint .
""",
    )
    tip = commit(repo, "example.py", '"""Module."""\n')
    assert pre_push.main(["origin"], update(tip)) == 1
    assert "pylint==1.2.3" in capfd.readouterr().err


@pytest.mark.parametrize("tracking", [False, True])
def test_integration_turn(repo, monkeypatch, capfd, tracking):
    monkeypatch.chdir(repo)
    commit(repo, "README", "root")
    git(repo, "switch", "-c", "topic")
    commit(repo, "feature", "work")
    old = commit(repo, "feature", "ready")
    git(repo, "switch", "main")
    base = commit(repo, "README", "upstream")
    if tracking:
        git(repo, "fetch", ".", "main:refs/remotes/origin/main")
    git(repo, "switch", "topic")
    git(repo, "rebase", "main")
    tip = sh("git rev-parse HEAD", repo).stdout.strip()
    monkeypatch.setenv("AGENT_MERGE_DIR", str(repo / ".git" / "queue"))
    owner = pre_push.merge_turn.Turn("org/repo", 42)
    waiting = pre_push.merge_turn.Turn("org/repo", 43)
    target = {"ref": "main", "sha": None if tracking else base}
    owner.update({"base": target, "head": {"ref": "owner", "sha": old}}, True)
    waiting.update({"base": target, "head": {"ref": "topic", "sha": old}}, True)
    monkeypatch.setattr(pre_push.ci_budget, "admit", lambda *_: True)
    argv = ["origin", "https://github.com/Org/Repo.git"]
    pending = update(tip, old, "refs/heads/topic")
    assert pre_push.main(argv, update(tip, old, "refs/heads/owner") + pending) == 1
    assert "PR #42 owns main; run agent-wait pr 43 --merge" in capfd.readouterr().err
    assert pre_push.main(argv, update(tip, old, "refs/heads/owner")) == 0
    fixed = commit(repo, "feature", "fix")
    assert pre_push.main(argv, update(fixed, old, "refs/heads/topic")) == 0
    assert pre_push.main(argv, update(fixed, tip, "refs/heads/topic")) == 0
    assert pre_push.main(argv, update(base, old, "refs/heads/topic")) == 0
    owner.finish()
    assert pre_push.main(argv, pending) == 0
    assert not pre_push.integration_only(old, old, base)
    assert not pre_push.integration_only(old, tip, "a" * 40)
