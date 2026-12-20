"""End-to-end tests of commit enforcement with real git: the wrapper first on PATH, the
hooks named by a system config, and every bypass tried in a throwaway repo."""

import pytest

from hooktest import git, own_hook, sh, stage

BAD_PY = "def f( a ):\n  return  a\n"
GOOD_PY = "def f(a):\n    return a\n"
REAL = "/usr/bin/git"
# A real git that loads no system config, so no hook runs: how unchecked upstream work is made.
HOOKLESS = f"GIT_CONFIG_SYSTEM=/dev/null {REAL}"
WRAPPED = "agent-guards git: refused"
REF_TXN = "agent-guards reference-transaction hook"
BLACK = "this commit would record unformatted files"


def head(repo):
    return sh(f"{REAL} rev-parse HEAD", repo).stdout.strip()


@pytest.fixture(name="based")
def based_fixture(stack):
    stage(stack, "good.py", GOOD_PY)
    assert sh("git commit -qm base", stack).returncode == 0
    return stack


def refused_by(proc, layer, repo=None, before=None):
    assert proc.returncode != 0, proc.stderr
    assert layer in proc.stderr, proc.stderr
    if repo is not None:
        assert head(repo) == before


def upstream_bad(repo, branch="upstream"):
    """Commit unformatted work on branch without hooks, as fetched upstream work arrives."""
    sh(f"{HOOKLESS} checkout -qb {branch}", repo)
    (repo / "bad.py").write_text(BAD_PY)
    assert sh(f"{HOOKLESS} add bad.py && {HOOKLESS} commit -qm upstream", repo).returncode == 0
    sh(f"{HOOKLESS} checkout -q main", repo)


def test_normal_commit_passes(based):
    before = head(based)
    stage(based, "more.py", GOOD_PY)
    proc = sh("git commit -qm more", based)
    assert proc.returncode == 0, proc.stderr
    assert head(based) != before


@pytest.mark.parametrize(
    "command, layer",
    [
        ("git commit -qnm x", WRAPPED),
        ("git commit -qm x", BLACK),
        ("git commit -q --no-ve''rify -m x", WRAPPED),
        ("git commit -q --no-ve\\rify -m x", WRAPPED),
        ("git commit -q $(printf -- '--no-%sify' ver) -m x", WRAPPED),
        ("git commit -q --no-veri -m x", WRAPPED),
        ("git -c core.hooksPath=/dev/null commit -qm x", WRAPPED),
        ("git -c core.hooks''Path=/dev/null commit -qm x", WRAPPED),
        (
            "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null "
            "git commit -qm x",
            WRAPPED,
        ),
        ("GIT_CONFIG_PARAMETERS=\"'core.hooksPath'='/dev/null'\" git commit -qm x", WRAPPED),
        ("git -c alias.ci='commit -n' ci -qm x", WRAPPED),
        ("git -c alias.ci='!git commit -n' ci -qm x", WRAPPED),
        (f"{REAL} commit -qnm x", REF_TXN),
        (f"{REAL} -c alias.ci='commit -n' ci -qm x", REF_TXN),
        (
            f"t=$({REAL} write-tree) && c=$({REAL} commit-tree $t -p HEAD -m x) && "
            f"{REAL} update-ref refs/heads/main $c",
            REF_TXN,
        ),
        (
            f"c=$({REAL} commit-tree $({REAL} write-tree) -p HEAD -m x) && {REAL} reset -q $c",
            REF_TXN,
        ),
    ],
)
def test_unformatted_commit_stopped(based, command, layer):
    before = head(based)
    stage(based, "bad.py", BAD_PY)
    refused_by(sh(command, based), layer, based, before)


@pytest.mark.parametrize(
    "command",
    [
        "git config core.hooks''Path /dev/null",
        "k=core.hooks; git config ${k}Path /dev/null",
        "git config set core.hooksPath /dev/null",
        "git config --worktree core.hooksPath /tmp",
        "git config alias.ci 'commit -n'",
        "git config alias.ci 'commit --no-verify'",
        "git config alias.sh '!git commit -n'",
        "git config alias.hp '-c core.hooksPath=/dev/null commit'",
    ],
)
def test_config_write_refused(based, command):
    proc = sh(command, based)
    refused_by(proc, WRAPPED)
    assert sh(f"{REAL} config --local --get-regexp 'hookspath|alias'", based).stdout == ""


def test_planted_hooks_path_refuses_every_command_until_unset(based):
    sh(f"{REAL} config core.hooksPath /dev/null", based)
    proc = sh("git status", based)
    refused_by(proc, WRAPPED)
    assert "local file:.git/config" in proc.stderr
    assert sh("git config --unset core.hooksPath", based).returncode == 0
    assert sh("git status", based).returncode == 0


def test_include_path_setting_hooks_path(based, tmp_path):
    (tmp_path / "x.cfg").write_text("[core]\n\thooksPath = /dev/null\n")
    refused_by(sh("git config include.path ../../x.cfg", based), WRAPPED)
    sh(f"{REAL} config include.path ../../x.cfg", based)
    refused_by(sh("git commit -qm x --allow-empty", based), WRAPPED)
    (tmp_path / "ok.cfg").write_text("[user]\n\tname = ok\n")
    assert sh("git config --unset include.path", based).returncode == 0
    assert sh("git config include.path ../../ok.cfg", based).returncode == 0


def test_planted_alias_refused(based):
    sh(f"{REAL} config alias.ci 'commit -n'", based)
    stage(based, "bad.py", BAD_PY)
    refused_by(sh("git ci -qm x", based), WRAPPED)
    sh(f"{REAL} config alias.sci '!git commit -n'", based)
    refused_by(sh("git sci -qm x", based), WRAPPED)
    sh(f"{REAL} config alias.st status", based)
    assert sh("git st", based).returncode == 0


@pytest.mark.parametrize(
    "command",
    [
        "git config --get core.hooksPath",
        "git config --system core.hooksPath",
        "git config --show-origin core.hooksPath",
        "git config --get-all core.hooksPath",
        "git config -l",
        "grep -c hooksPath .git/config || true",
        "git -c user.name=x log --oneline",
    ],
)
def test_read_only_queries_pass(based, command):
    proc = sh(command, based)
    assert proc.returncode == 0, proc.stderr


def test_commit_message_naming_no_verify_passes(based):
    stage(based, "more.py", GOOD_PY)
    proc = sh("git commit -q -F - <<EOF\nnever pass --no-verify\n\ngit commit -n too\nEOF", based)
    assert proc.returncode == 0, proc.stderr


def test_amend(based):
    stage(based, "bad.py", BAD_PY)
    refused_by(sh(f"{REAL} commit -q --amend --no-edit -n", based), REF_TXN)
    sh(f"{REAL} reset -q", based)
    assert sh("git commit -q --amend -m renamed", based).returncode == 0


def test_initial_commit(stack):
    stage(stack, "bad.py", BAD_PY)
    refused_by(sh(f"{REAL} commit -qnm root", stack), REF_TXN)
    assert sh(f"{REAL} rev-parse -q --verify HEAD", stack).returncode != 0
    stage(stack, "bad.py", GOOD_PY)
    assert sh(f"{REAL} commit -qnm root", stack).returncode == 0


def test_deleted_and_binary_files_pass(based):
    (based / "blob.py.bin").write_bytes(bytes(range(256)))
    git(based, "add", "blob.py.bin")
    git(based, "rm", "-q", "good.py")
    proc = sh(f"{REAL} commit -qnm churn", based)
    assert proc.returncode == 0, proc.stderr


def test_stash_passes_but_its_commits_are_checked_on_a_branch(based):
    (based / "good.py").write_text(BAD_PY)
    assert sh("git stash -q", based).returncode == 0
    assert sh("git stash list", based).stdout
    refused_by(sh(f"{REAL} branch from-stash stash@{{0}}", based), REF_TXN)
    assert sh("git stash pop -q", based).returncode == 0


def advance(repo):
    """Commit on main, so work replayed onto it makes new commits rather than the same ones."""
    stage(repo, "other.py", GOOD_PY)
    assert sh("git commit -qm other", repo).returncode == 0


def test_cherry_pick_of_unformatted_commit_blocked(based):
    upstream_bad(based)
    advance(based)
    before = head(based)
    refused_by(sh(f"{REAL} cherry-pick upstream", based), REF_TXN, based, before)


def test_revert_reintroducing_unformatted_content_blocked(based):
    upstream_bad(based)
    sh(f"{HOOKLESS} merge -q --ff-only upstream", based)
    (based / "bad.py").write_text(GOOD_PY)
    git(based, "add", "bad.py")
    assert sh("git commit -qm format", based).returncode == 0
    before = head(based)
    refused_by(sh(f"{REAL} revert --no-edit HEAD", based), REF_TXN, based, before)


def test_am_of_unformatted_patch_blocked(based, tmp_path):
    upstream_bad(based)
    advance(based)
    sh(f"{REAL} format-patch -q -1 upstream -o {tmp_path}/patches", based)
    before = head(based)
    proc = sh(f"{REAL} am -q {tmp_path}/patches/*.patch", based)
    refused_by(proc, REF_TXN, based, before)


def test_rebase(based):
    upstream_bad(based, "topic")
    before = sh(f"{REAL} rev-parse topic", based).stdout
    stage(based, "other.py", GOOD_PY)
    assert sh("git commit -qm other", based).returncode == 0
    refused_by(sh(f"{REAL} rebase -q main topic", based), REF_TXN)
    sh(f"{REAL} rebase --abort", based)
    assert sh(f"{REAL} rev-parse topic", based).stdout == before
    sh(f"{REAL} checkout -q main", based)
    sh("git checkout -qb clean main~1", based)
    stage(based, "clean.py", GOOD_PY)
    assert sh("git commit -qm clean", based).returncode == 0
    proc = sh("git rebase -q main", based)
    assert proc.returncode == 0, proc.stderr


def test_clean_merge_of_existing_work_passes(based):
    upstream_bad(based)
    stage(based, "other.py", GOOD_PY)
    assert sh("git commit -qm other", based).returncode == 0
    proc = sh("git merge -q --no-ff -m merge upstream", based)
    assert proc.returncode == 0, proc.stderr


def conflict(repo):
    sh("git checkout -qb side", repo)
    (repo / "good.py").write_text("def f(a):\n    return a + 1\n")
    sh("git commit -qam side", repo)
    sh("git checkout -q main", repo)
    (repo / "good.py").write_text("def f(a):\n    return a + 2\n")
    sh("git commit -qam main", repo)
    assert sh("git merge -q side", repo).returncode != 0


def test_conflicted_merge_resolution_is_checked(based):
    conflict(based)
    (based / "good.py").write_text("def f( a ):\n    return a+3\n")
    git(based, "add", "good.py")
    before = head(based)
    refused_by(sh("git commit -q --no-edit", based), BLACK, based, before)
    refused_by(sh(f"{REAL} commit -q --no-edit -n", based), REF_TXN, based, before)
    (based / "good.py").write_text("def f(a):\n    return a + 3\n")
    git(based, "add", "good.py")
    proc = sh("git commit -q --no-edit", based)
    assert proc.returncode == 0, proc.stderr


def test_merge_of_new_formatted_work_passes(based):
    sh("git checkout -qb side", based)
    stage(based, "side.py", GOOD_PY)
    sh("git commit -qm side", based)
    sh("git checkout -q main", based)
    proc = sh("git merge -q --no-ff -m merge side", based)
    assert proc.returncode == 0, proc.stderr
    assert "pre-merge-commit: 1 staged file(s) pass" not in proc.stderr


def test_upstream_flow_is_not_checked(based, tmp_path):
    upstream = tmp_path / "up"
    sh(f"{HOOKLESS} clone -q {based} {upstream}", tmp_path)
    clone = tmp_path / "clone"
    assert sh(f"git clone -q {upstream} {clone}", tmp_path).returncode == 0
    for name in ("a", "b"):
        (upstream / f"{name}.py").write_text(BAD_PY)
        sh(
            f"{HOOKLESS} add . && {HOOKLESS} -c user.name=u -c user.email=u@x commit -qm {name}",
            upstream,
        )
    for command in (
        "git fetch -q",
        "git branch -q from-upstream origin/main",
        "git pull -q --ff-only",
        "git worktree add -q .claude/worktrees/w origin/main",
    ):
        proc = sh(command, clone)
        assert proc.returncode == 0, (command, proc.stderr)
    assert (clone / "a.py").exists()


def test_detached_head_commit_checked(based):
    sh("git checkout -q --detach", based)
    stage(based, "bad.py", BAD_PY)
    refused_by(sh(f"{REAL} commit -qnm x", based), REF_TXN)


def test_linked_worktree(based):
    linked = based / ".claude" / "worktrees" / "w"
    assert sh(f"git worktree add -q -b w {linked}", based).returncode == 0
    stage(linked, "bad.py", BAD_PY)
    refused_by(sh("git commit -qm x", linked), BLACK)
    refused_by(sh(f"{REAL} commit -qnm x", linked), REF_TXN)
    stage(linked, "bad.py", GOOD_PY)
    assert sh("git commit -qm x", linked).returncode == 0


@pytest.mark.parametrize(
    "command",
    [
        "c=$(/usr/bin/git commit-tree $(/usr/bin/git write-tree) -p HEAD -m x) && git tag t $c",
        "c=$(/usr/bin/git commit-tree $(/usr/bin/git write-tree) -p HEAD -m x) && "
        "git update-ref refs/remotes/origin/x $c",
    ],
)
def test_laundering_through_tags_and_remotes_refused(based, command):
    stage(based, "bad.py", BAD_PY)
    refused_by(sh(command, based), WRAPPED)


def test_tagging_existing_commits_passes(based):
    assert sh("git tag v1 HEAD && git tag -a -m rel v2 && git tag -d v1", based).returncode == 0


def test_repos_own_hooks_are_chained(based, tmp_path):
    log = tmp_path / "states"
    own_hook(based, f'echo "$1" >> {log}; cat > /dev/null', "reference-transaction")
    own_hook(based, f"echo pre-merge >> {log}", "pre-merge-commit")
    stage(based, "more.py", GOOD_PY)
    assert sh("git commit -qm more", based).returncode == 0
    assert {"prepared", "committed"} <= set(log.read_text().split())
    sh("git checkout -qb side HEAD~1", based)
    stage(based, "side.py", GOOD_PY)
    sh("git commit -qm side", based)
    log.write_text("")
    assert sh("git merge -q --no-ff -m m main", based).returncode == 0
    assert "pre-merge" in log.read_text().split()
    own_hook(based, 'cat > /dev/null; [ "$1" != prepared ]', "reference-transaction")
    stage(based, "late.py", GOOD_PY)
    assert sh("git commit -qm late", based).returncode != 0
