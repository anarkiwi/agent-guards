"""Tests for mine_commands over small session logs in each client's format."""

import json

import mine_commands

MERGE = "gh pr merge 3 --squash"
PUSH = "git push 2>&1 | tail -1"


def jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\nnot json\n[1]\n")


def claude_use(command, background=None, name="Bash"):
    tool_input = {"command": command}
    if background is not None:
        tool_input["run_in_background"] = background
    return {
        "type": "assistant",
        "cwd": "/work",
        "message": {
            "content": [{"type": "text"}, {"type": "tool_use", "name": name, "input": tool_input}]
        },
    }


def codex_call(name, arguments):
    return {
        "type": "response_item",
        "payload": {"type": "function_call", "name": name, "arguments": json.dumps(arguments)},
    }


def logs(tmp_path):
    claude = tmp_path / "claude"
    jsonl(
        claude / "proj" / "s1.jsonl",
        [
            claude_use(MERGE),
            claude_use(MERGE),
            claude_use("agent-wait pr 3 --merge"),
            claude_use("agent-wait pr 4 --merge", background=True),
            claude_use("ls", name="Read"),
            {"type": "user", "message": "text"},
        ],
    )
    codex = tmp_path / "codex"
    jsonl(
        codex / "2026" / "12" / "rollout-1.jsonl",
        [
            codex_call("shell", {"command": ["bash", "-lc", PUSH], "workdir": "/w"}),
            codex_call("exec_command", {"cmd": "sleep 30; curl -s x"}),
            codex_call("shell", {"command": ["ls", "-la"]}),
            codex_call("shell", {"command": [1, 2]}),
            codex_call("apply_patch", {"command": "x"}),
            {
                "type": "response_item",
                "payload": {"type": "function_call", "name": "shell", "arguments": "{bad"},
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call", "name": "shell", "arguments": "[]"},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "local_shell_call",
                    "action": {"command": ["bash", "-c", "agent-wait pid 1"]},
                },
            },
        ],
    )
    opencode = tmp_path / "opencode" / "ses" / "msg"
    opencode.mkdir(parents=True)
    (opencode / "p1.json").write_text(
        json.dumps({"type": "tool", "tool": "bash", "state": {"input": {"command": "watch ls"}}})
    )
    (opencode / "p2.json").write_text(json.dumps({"type": "text", "text": "hi"}))
    (opencode / "p3.json").write_text("{broken")
    return {"--claude": claude, "--codex": codex, "--opencode": tmp_path / "opencode"}


def argv(roots, *extra):
    out = []
    for flag, path in roots.items():
        out += [flag, str(path)]
    return out + list(extra)


def test_mines_every_client_and_judges_with_the_guard(tmp_path, capsys):
    out = tmp_path / "fixtures.json"
    assert mine_commands.main(argv(logs(tmp_path), "-o", str(out))) == 0
    records = {(r["client"], r["command"]): r for r in json.loads(out.read_text())}
    merge = records[("claude", MERGE)]
    assert merge["count"] == 2 and merge["denied"] == ["pr:0"] and merge["cwd"] == "/work"
    assert records[("claude", "agent-wait pr 3 --merge")]["denied"] == ["foreground"]
    assert records[("claude", "agent-wait pr 4 --merge")]["denied"] == []
    assert records[("codex", PUSH)]["denied"] == ["hidden:git push|tail"]
    assert records[("codex", PUSH)]["cwd"] == "/w"
    assert records[("codex", "sleep 30; curl -s x")]["denied"][0].startswith("sleep:")
    assert records[("codex", "ls -la")]["denied"] == []
    assert records[("codex", "agent-wait pid 1")]["denied"] == []
    assert records[("opencode", "watch ls")]["denied"] == ["cmd:0"]
    assert len(records) == 8
    err = capsys.readouterr().err
    assert "8 distinct shell calls (9 in all); 5 denied" in err
    assert "7/7 files" not in err and "3/3 files" not in err
    assert "files, 8 commands, 5 denied\n" in err
    assert f"pr:0 x1: {mine_commands.waiters.load().message('pr:0')[:40]}" in err


def test_denied_only_to_stdout_and_missing_roots(tmp_path, capsys):
    roots = logs(tmp_path)
    roots["--opencode"] = tmp_path / "absent"
    assert mine_commands.main(argv(roots, "--denied-only")) == 0
    records = json.loads(capsys.readouterr().out)
    assert all(r["denied"] for r in records)
    assert {r["client"] for r in records} == {"claude", "codex"}


def test_script_text():
    assert mine_commands.script(["bash", "-lc", "a | b"]) == "a | b"
    assert mine_commands.script(["git", "commit", "-m", "a b"]) == "git commit -m 'a b'"
    assert mine_commands.script(None) is None
