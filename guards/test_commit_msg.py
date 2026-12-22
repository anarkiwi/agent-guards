"""Attribution checks on Git messages and repository hooks."""

import pytest

import commit_msg
from hooktest import own_hook, sh

CLAUDE = "Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>"
CODEX = "Co-authored-by: OpenAI Codex <codex@openai.com>"


@pytest.fixture(autouse=True)
def clear_session(monkeypatch):
    for keys in commit_msg.SESSIONS.values():
        for key in keys:
            monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize(
    "marker,credit,expected",
    [
        ("CODEX_THREAD_ID", CLAUDE, "Claude Code"),
        ("CODEX_SESSION_ID", "CO-AUTHORED-BY: Bot <noreply@anthropic.com>", "Claude Code"),
        ("CLAUDECODE", CODEX, "Codex"),
        ("CLAUDE_CODE_ENTRYPOINT", "Co-authored-by: OpenCode <bot@example.org>", "OpenCode"),
        ("OPENCODE", "Co-authored-by: Claude Sonnet 4 <bot@example.org>", "Claude Code"),
    ],
)
def test_wrong_agent(stack, monkeypatch, marker, credit, expected):
    monkeypatch.setenv(marker, "1")
    result = sh(f"git commit --allow-empty -m subject -m '{credit}'", stack)
    assert result.returncode
    assert f"credits {expected}" in result.stderr
    assert sh("git rev-parse --verify HEAD", stack).returncode


def test_local_hook_edits(stack, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", "thread")
    own_hook(stack, f"""printf '\\n{CLAUDE}\\n' >> "$1" """, "commit-msg")
    assert "credits Claude Code" in sh("git commit --allow-empty -m subject", stack).stderr


def test_local_hook_veto(repo, monkeypatch):
    monkeypatch.chdir(repo)
    own_hook(repo, "exit 7", "commit-msg")
    assert commit_msg.main(["message"]) == 7


def test_session(repo, monkeypatch):
    monkeypatch.chdir(repo)
    message = repo / "message"
    message.write_text(f"subject\n\n{CLAUDE}\n")
    assert commit_msg.main([message]) == 0
    monkeypatch.setenv("CODEX_THREAD_ID", "thread")
    assert commit_msg.main([message]) == 1
    message.write_text(
        f"subject\n\n{CLAUDE}\n\nExample above.\n\n{CODEX}\n"
        "Co-authored-by: Claude Martin <person@example.org>\nSigned-off-by: OpenCode\n"
    )
    assert commit_msg.main([message]) == 0
    assert commit_msg.main(["missing"]) == 1
    monkeypatch.setenv("CLAUDECODE", "1")
    assert commit_msg.active_client() is None
