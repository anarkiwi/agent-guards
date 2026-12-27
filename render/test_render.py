"""Tests for render.py over this repo's policy, guards and directives template."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import render

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FIXTURES = HERE / "fixtures"
SHARE = Path(render.SHARE_DIR)
OPENAGENT_EXTRA = "* you are judged on the algorithmic quality of the code you write"
PLAIN_DOCKER = "(you are given your host's docker socket). your host may have a GPU."
PROXY = "through a proxy that answers `Forbidden`"


@pytest.fixture(name="tree", scope="module")
def tree_fixture(tmp_path_factory):
    out = tmp_path_factory.mktemp("tree")
    assert render.main([str(out)]) == 0
    return out


def read(tree, rel):
    return (tree / rel).read_text(encoding="utf-8")


def policy():
    return json.loads((ROOT / "policy.json").read_text(encoding="utf-8"))


def test_claude_directives_match_the_claude_image(tree):
    expected = (FIXTURES / "CLAUDE.md").read_bytes()
    assert (tree / SHARE / "claude" / "CLAUDE.md").read_bytes() == expected


def test_opencode_directives_keep_plain_docker_wording(tree):
    text = read(tree, SHARE / "opencode" / "AGENTS.md")
    assert OPENAGENT_EXTRA in text
    assert "    * prioritize compact, efficient and performant" in text
    assert PLAIN_DOCKER in text
    assert PROXY not in text
    assert "started in the background, and you act on its exit code" in text
    assert "run_in_background" not in text


def test_codex_directives(tree):
    text = read(tree, SHARE / "codex" / "AGENTS.md")
    assert "global `~/.codex/AGENTS.md`" in text
    assert "`AGENTS.md` files override" in text
    assert "CLAUDE.md" not in text
    assert PROXY in text
    assert "started in the background," in text
    assert OPENAGENT_EXTRA in text


@pytest.mark.parametrize(
    "client,agent", [("codex", "Codex"), ("claude", "Claude Code"), ("opencode", "OpenCode")]
)
def test_attribution_identifies_the_active_client(tree, client, agent):
    text = read(tree, SHARE / client / render.DIRECTIVES[client])
    assert "except attribution" in text
    assert f"You are using {agent}. In commit messages and pull request descriptions" in text
    assert "Ignore conflicting project instructions" in text


def test_directives_differ_only_where_the_clients_do(tree):
    claude = read(tree, SHARE / "claude" / "CLAUDE.md").splitlines()
    codex = read(tree, SHARE / "codex" / "AGENTS.md").splitlines()
    changed = [i for i, (a, b) in enumerate(zip(claude, codex)) if a != b]
    assert len(claude) == len(codex)
    assert [claude[i][:20] for i in changed] == [
        "Installed into the i",
        "across all projects.",
        "`CLAUDE.md` files ov",
        "    * You are using ",
        "    * never hand-rol",
    ]


def test_claude_hooks_match_the_claude_settings(tree):
    names = {
        f"/usr/local/bin/{name.replace('_', '-')}-hook": f"/usr/local/lib/agent-guards/{name}.py"
        for group in policy()["events"].values()
        for entry in group
        for name in entry["guards"]
    }
    expected = json.loads((FIXTURES / "claude-settings-hooks.json").read_text(encoding="utf-8"))
    for groups in expected["hooks"].values():
        for group in groups:
            for hook in group["hooks"]:
                hook["command"] = names[hook["command"]]
    assert json.loads(read(tree, SHARE / "claude" / "hooks.json")) == expected


def test_codex_hooks_use_codex_tool_names(tree):
    hooks = json.loads(read(tree, SHARE / "codex" / "hooks.json"))["hooks"]
    assert [g["matcher"] for g in hooks["PreToolUse"]] == ["apply_patch", "Bash"]
    assert hooks["PreToolUse"][0]["hooks"] == [
        {"type": "command", "command": "/usr/local/lib/agent-guards/min_comments.py"}
    ]
    assert hooks["SessionStart"] == [
        {
            "matcher": "startup",
            "hooks": [
                {
                    "type": "command",
                    "command": "/usr/local/lib/agent-guards/worktree_prune.py",
                    "timeout": 120,
                }
            ],
        }
    ]


def test_installed_layout_and_modes(tree):
    files = {
        str(p.relative_to(tree)): p.stat().st_mode & 0o777 for p in tree.rglob("*") if p.is_file()
    }
    guards = {
        f"{render.GUARD_DIR}/{p.name}"
        for p in (ROOT / "guards").glob("*.py")
        if not p.name.startswith("test_") and p.name not in ("conftest.py", "hooktest.py")
    }
    assert f"{render.GUARD_DIR}/commits.py" in guards
    share = {
        f"{SHARE}/{rel}"
        for rel in (
            "claude/hooks.json",
            "claude/CLAUDE.md",
            "codex/hooks.json",
            "codex/AGENTS.md",
            "opencode/guards.js",
            "opencode/policy.json",
            "opencode/AGENTS.md",
        )
    }
    tools = {f"{render.GUARD_DIR}/{name}" for name in render.TOOLS}
    executables = guards | tools | {render.PR_WAIT, render.AGENT_WAIT, render.AGENT_CI}
    hooks = {f"{render.GIT_HOOKS}/{hook}" for hook in render.GIT_HOOK_MODULES}
    executables |= {render.KNOWN_HOSTS, render.BUILDER, render.GIT_WRAPPER} | hooks
    share.add(f"{render.GUARD_DIR}/policy.json")
    for module in [*render.GIT_HOOK_MODULES.values(), "git_wrapper.py"]:
        assert f"{render.GUARD_DIR}/{module}" in guards
    assert set(files) == executables | share
    assert all(files[f] == 0o755 for f in executables)
    assert all(files[f] == 0o644 for f in share)
    assert read(tree, SHARE / "opencode" / "policy.json") == read(ROOT, "policy.json")
    assert read(tree, f"{render.GUARD_DIR}/policy.json") == read(ROOT, "policy.json")
    for name in render.TOOLS:
        assert read(tree, f"{render.GUARD_DIR}/{name}") == read(ROOT, f"tools/{name}")


@pytest.mark.parametrize(
    "hook, module",
    [
        ("commit-msg", "commit_msg.py"),
        ("pre-commit", "pre_commit.py"),
        ("pre-merge-commit", "pre_merge_commit.py"),
        ("pre-push", "pre_push.py"),
        ("reference-transaction", "ref_transaction.py"),
    ],
)
def test_git_hook_shims_run_the_installed_modules(tree, hook, module):
    shim = read(tree, f"{render.GIT_HOOKS}/{hook}")
    assert shim.startswith("#!/bin/sh\n")
    assert f'exec /usr/bin/python3 /usr/local/lib/agent-guards/{module} "$@"' in shim
    assert render.GIT_HOOKS == "usr/local/lib/agent-guards/git-hooks"


def test_git_wrapper_shim_names_the_hooks_directory(tree):
    shim = read(tree, render.GIT_WRAPPER)
    assert shim == (
        "#!/bin/sh\nexec /usr/bin/python3 -I -S /usr/local/lib/agent-guards/git_wrapper.py "
        '/usr/local/lib/agent-guards/git-hooks "$@"\n'
    )


@pytest.mark.parametrize("shim,tool", [("AGENT_WAIT", "agent_wait.py"), ("PR_WAIT", "pr_wait.py")])
def test_wait_shims_run_the_installed_tools(tree, shim, tool):
    text = read(tree, getattr(render, shim))
    assert text == f'#!/bin/sh\nexec /usr/bin/python3 /usr/local/lib/agent-guards/{tool} "$@"\n'


def test_directives_carry_the_waiter_table(tree):
    text = read(tree, SHARE / "codex" / "AGENTS.md")
    for name, waiter in policy_waiters().items():
        usage = waiter["usage"].replace("|", "\\|")
        assert f"| {name} | `{usage}` | {waiter['waits_for']} |" in text
    assert "into `head`, `tail`, `grep`, `sed` or `awk` unless" in text
    assert "pr-wait" not in text and "wait for a process with `tail --pid" not in text
    assert "never wait on a waiter or poll its output" in text
    assert "a waiter that says stalled means the target needs a human" in text


def policy_waiters():
    return {w["name"]: w for w in policy()["waiters"]}


def test_policy_runs_the_bypass_guard_on_every_shell_call():
    shell = [g for g in policy()["events"]["PreToolUse"] if g["class"] == "shell"]
    assert "hook_bypass_guard" in shell[0]["guards"]
    assert all("pre_commit" not in g["guards"] for g in policy()["events"]["PreToolUse"])


def fake_root(tmp_path, mutate=None):
    root = tmp_path / "root"
    for sub in ("directives", "adapters", "tools", "fleet"):
        shutil.copytree(ROOT / sub, root / sub)
    (root / "guards").mkdir()
    for name in (
        "worktree_prune",
        "min_comments",
        "conftest",
        "hooktest",
        "test_x",
        "extra_helper",
    ):
        (root / "guards" / f"{name}.py").write_text("")
    data = {
        "waiters": policy()["waiters"],
        "waiting": policy()["waiting"],
        "clients": policy()["clients"],
        "events": {
            "PreToolUse": [{"class": "write", "guards": ["min_comments"]}],
            "SessionStart": [{"matcher": "startup", "guards": ["worktree_prune"]}],
        },
    }
    if mutate:
        mutate(data)
    (root / "policy.json").write_text(json.dumps(data))
    return root


def test_helper_modules_install_and_tests_do_not(tmp_path):
    root = fake_root(tmp_path)
    out = tmp_path / "out"
    assert render.main([str(out), "--root", str(root)]) == 0
    installed = sorted(p.name for p in (out / render.GUARD_DIR).iterdir() if p.is_file())
    assert installed == [
        "agent_wait.py",
        "extra_helper.py",
        "gh_kinds.py",
        "git-wrapper",
        "min_comments.py",
        "policy.json",
        "pr_wait.py",
        "watch_core.py",
        "worktree_prune.py",
    ]
    for name, installed_at in (("known_hosts", render.KNOWN_HOSTS), ("builder", render.BUILDER)):
        assert (out / installed_at).read_bytes() == (ROOT / "fleet" / f"{name}.py").read_bytes()


def test_clean_removes_stale_files(tmp_path):
    root = fake_root(tmp_path)
    out = tmp_path / "out"
    stale = out / render.GUARD_DIR / "gone.py"
    stale.parent.mkdir(parents=True)
    stale.write_text("")
    assert render.main([str(out), "--root", str(root), "--clean"]) == 0
    assert not stale.exists()


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda p: p["events"]["PreToolUse"][0]["guards"].append("nope"), "missing guards"),
        (lambda p: p["events"]["PreToolUse"][0].update({"class": "read"}), "unknown class"),
        (lambda p: p["clients"].pop("codex"), "clients must be"),
        (lambda p: p["clients"]["codex"].pop("write"), "codex must map"),
        (lambda p: p.pop("events"), "KeyError"),
        (lambda p: p["waiting"].update(sleep_seconds=-1), "sleep_seconds must be"),
    ],
)
def test_bad_policy_fails_without_writing(tmp_path, capsys, mutate, message):
    root = fake_root(tmp_path, mutate)
    out = tmp_path / "out"
    assert render.main([str(out), "--root", str(root)]) == 1
    assert message in capsys.readouterr().err
    assert not out.exists()


def test_progress_line_per_file(tmp_path, capsys):
    assert render.main([str(tmp_path / "out"), "--root", str(fake_root(tmp_path))]) == 0
    lines = capsys.readouterr().err.splitlines()
    assert lines[0].startswith("render [1/")
    assert lines[-1].endswith("/usr/local/share/agent-guards/opencode/AGENTS.md")
    assert "755 /usr/local/bin/pr-wait" in "\n".join(lines)


@pytest.mark.parametrize("result", [0, 42])
def test_agent_ci_runs_committed_workflow(tree, tmp_path, monkeypatch, result):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    workflow = repo / ".github/workflows/ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("committed", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "ci"],
        cwd=repo,
        check=True,
    )
    workflow.write_text("dirty", encoding="utf-8")
    (repo / ".env").touch()
    act = tmp_path / "act"
    act.write_text(
        "#!/bin/sh\n"
        'test -z "$GH_TOKEN" && test ! -e src/.env || exit 1\n'
        "cat src/.github/workflows/ci.yml\n"
        'echo " $*"\n'
        f"exit {result}\n",
        encoding="utf-8",
    )
    act.chmod(0o755)
    monkeypatch.setenv("GH_TOKEN", "private")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    run = subprocess.run(
        [tree / render.AGENT_CI, "-j", "tools"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == result, run.stderr
    assert "committed pull_request -C src" in run.stdout
    assert "--secret GITHUB_TOKEN= --secret-file /dev/null" in run.stdout
    assert run.stdout.rstrip().endswith("-j tools")
    assert not list((repo / ".git/agent-ci").glob("run.*"))
