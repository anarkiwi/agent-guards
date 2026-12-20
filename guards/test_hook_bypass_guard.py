"""Tests for the hook_bypass_guard PreToolUse guard."""

import pytest

import hook_bypass_guard
import hooktest
from hooktest import bash, reason


def run(payload, monkeypatch, capsys):
    return hooktest.drive(hook_bypass_guard.main, payload, monkeypatch, capsys)


@pytest.mark.parametrize(
    "command, named",
    [
        ("git commit --no-verify -m x", "--no-verify"),
        ("git commit --no-veri -m x", "--no-verify"),
        ("git merge --no-verify topic", "--no-verify"),
        ("git push --no-verify origin main", "--no-verify"),
        ("git rebase --no-verify main", "--no-verify"),
        ("git am --no-verify < p", "--no-verify"),
        ("git commit -n -m x", "-n is --no-verify"),
        ("git commit -nm x", "-n is --no-verify"),
        ("git commit -anm x", "-n is --no-verify"),
        ("git commit -m x -n", "-n is --no-verify"),
        ("VAR=1 sudo git -C /r commit -n", "-n is --no-verify"),
        ("bash -c 'git commit -n -m x'", "-n is --no-verify"),
        ('sh -ec "cd r && git commit -qn"', "-n is --no-verify"),
        ("eval git commit -n", "-n is --no-verify"),
        ("echo f | xargs -I{} git commit -n {}", "-n is --no-verify"),
        ("bash <<EOF\ngit commit -n -m x\nEOF", "-n is --no-verify"),
        ("bash -c 'git commit --no-verify'", "--no-verify"),
        ("cat <<EOF | sh\ngit commit --no-verify\nEOF", "--no-verify"),
        ("git -c core.hooksPath=/dev/null commit -m x", "core.hooksPath"),
        ("git -c CORE.HOOKSPATH=/x commit", "core.hooksPath"),
        ("git config core.hooksPath /tmp/none", "core.hooksPath"),
        ("git config --system --unset core.hookspath", "core.hooksPath"),
        ("git config core.hooks''Path /dev/null", "core.hooksPath"),
        ("git config core.hooks\\Path /dev/null", "core.hooksPath"),
        ("k=core.hooks; git config ${k}Path x", "named by an expansion"),
        ("git -c core.hooks$x=/dev/null commit", "named by an expansion"),
        ("git --config-env=core.hooksPath=V commit", "core.hooksPath"),
        ("git config alias.ci 'commit -n'", "alias"),
        ("git config alias.ci '!git commit --no-verify'", "shell alias"),
        ("git -c alias.ci='commit -n' ci", "alias"),
        ("git -c alias.ci='!git commit -n' ci", "alias"),
        ("git config alias.c '!git add . && git commit -qn'", "alias"),
        ('git config alias.c "\'unbalanced" && git commit -n', "-n is --no-verify"),
        ("git commit --no-ve''rify -m x", "--no-verify"),
        ("git commit --no-ve\\rify -m x", "--no-verify"),
        ("git push --no-veri", "an abbreviation of --no-verify"),
        ("git commit $(printf -- '--no-%sify' ver)", "built by a shell expansion"),
        ("git commit --no-ve$(echo r)ify", "built by a shell expansion"),
        ("git commit --no-$x", "built by a shell expansion"),
        ("x=--no-verify; git commit $x", "--no-verify in a variable"),
        ("export GIT_CONFIG_NO${x}SYSTEM=1", "named by an expansion"),
        ("GIT_CONFIG_PARAMETERS=\"'core.hooksPath'=''\" git commit", "core.hooksPath"),
        ("tee -a .git/config <<< '[core] hooksPath = x'", "core.hooksPath"),
        ("GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath git commit", "core.hooksPath"),
        ("printf '[core]\\n\\thooksPath = x\\n' >> .git/config", "core.hooksPath"),
        ("GIT_CONFIG_NOSYSTEM=1 git commit -m x", "GIT_CONFIG_NOSYSTEM"),
        ("export GIT_CONFIG_SYSTEM=/dev/null", "GIT_CONFIG_SYSTEM"),
        ("sed -i s/x/GIT_CONFIG_GLOBAL/ f", "GIT_CONFIG_GLOBAL"),
        ("env GIT_CONFIG_GLOBAL=/x git commit", "GIT_CONFIG_GLOBAL"),
        ('git commit -m "don\'t --no-verify" --no-verify', "--no-verify"),
    ],
)
def test_bypass_denied(command, named, tmp_path, monkeypatch, capsys):
    detail = reason(run(bash(command, tmp_path), monkeypatch, capsys))
    assert "managed by the container" in detail
    assert named in detail
    assert "Fix the problem the hook reports instead" in detail


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m x",
        "git commit -am wip",
        "git commit -m n",
        "git commit -mn",
        "git commit -m 'explain why --no-verify is refused'",
        "git commit --message='--no-verify is refused'",
        "git commit -m \"$(cat <<'EOF'\nnever pass --no-verify\nEOF\n)\"",
        "bash -c \"git commit -m 'no --no-verify here'\"",
        "git merge -n topic",
        "git log -n 3",
        "git config user.name x",
        "head -n 5 f",
        "bash -x script.sh",
        "bash -c",
        "xargs",
        "echo GIT_CONFIG",
        "git commit -F - <<EOF\nnever pass --no-verify\ngit commit --no-verify\nEOF",
        "git commit -q -F- <<'EOF'\nwhy hooksPath matters\nEOF",
        "git config --get core.hooksPath",
        "git config --get-all core.hooksPath",
        "git config --show-origin core.hooksPath",
        "git config --system core.hooksPath",
        "git config core.hooksPath",
        "git config --list --show-origin",
        "git config --unset core.hooksPath",
        "git config --global --unset-all core.hooksPath",
        "git config alias.st 'status -s'",
        "git config alias.l '!git log --oneline'",
        "git -c alias.x='log -n 3' x",
        "git -c user.name=x commit -m y",
        "grep hooksPath README.md",
        "rg -n 'no-verify|hooksPath' docs",
        "cat .git/config | grep -i hookspath",
        "git push origin $(git branch --show-current)",
        'git commit -m "use --no-$flag carefully"',
        "echo GIT_CONFIG_SYSTEM is documented",
        "python3 <<EOF\nprint('--no-verify')\nEOF",
    ],
)
def test_ordinary_commands_allowed(command, tmp_path, monkeypatch, capsys):
    assert run(bash(command, tmp_path), monkeypatch, capsys) == ""


def test_non_bash_payload_allowed(monkeypatch, capsys):
    payload = {"tool_name": "Write", "tool_input": {"file_path": "x", "content": "--no-verify"}}
    assert run(payload, monkeypatch, capsys) == ""


def test_codex_payload_denied(tmp_path, monkeypatch, capsys):
    payload = hooktest.codex_bash("git commit --no-verify -m x", tmp_path)
    assert "--no-verify" in reason(run(payload, monkeypatch, capsys))


def test_unparseable_command_still_scanned(tmp_path, monkeypatch, capsys):
    detail = reason(run(bash("git commit --no-verify -m 'oops", tmp_path), monkeypatch, capsys))
    assert "--no-verify" in detail


def test_nesting_is_bounded():
    command = "git commit -n"
    for _ in range(hook_bypass_guard.MAX_DEPTH + 2):
        command = f"eval {command}"
    assert not hook_bypass_guard.bypasses(command)
    assert hook_bypass_guard.bypasses("eval eval git commit -n") == [
        "`git commit -n` (-n is --no-verify)"
    ]
