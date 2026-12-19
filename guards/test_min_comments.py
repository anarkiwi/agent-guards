"""Tests for the min_comments PreToolUse guard."""

import io
import json
import subprocess
import sys

import pytest

import hooktest
import min_comments

HOOK = min_comments.__file__


def run(payload, monkeypatch, capsys):
    return hooktest.drive(min_comments.main, payload, monkeypatch, capsys)


def write(path, content):
    return {"tool_name": "Write", "tool_input": {"file_path": path, "content": content}}


def denied(out):
    return bool(out) and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


GOOGLE_SECTIONS = (
    "def add(a, b):\n"
    '    """Sum two numbers.\n\n'
    "    Args:\n        a: first addend.\n        b: second addend.\n\n"
    "    Returns:\n        The sum.\n\n"
    "    Raises:\n        TypeError: if inputs are not numeric.\n"
    '    """\n    return a + b\n'
)

NUMPY_SECTIONS = (
    "def add(a, b):\n"
    '    """Sum two numbers.\n\n'
    "    Parameters\n    ----------\n    a : int\n        first.\n    b : int\n        second.\n\n"
    "    Returns\n    -------\n    int\n        the sum.\n"
    '    """\n    return a + b\n'
)

VERBOSE = [
    '"""Summary.\n\none\ntwo\nthree\nfour\n"""\nx = 1\n',
    'def f():\n    """Summary.\n\n    one\n    two\n    three\n    four\n    """\n    return 1\n',
    'class C:\n    """Summary.\n\n    one\n    two\n    three\n    four\n    """\n',
    "# first note\n# second note\nx = 1\n",
    "x = 1\n# a\n# b\n# c\ny = 2\n",
    "def f():\n    # step one\n    # step two\n    return 1\n",
]

TERSE = [
    'def f():\n    """Summary.\n\n    one\n    two\n    three\n    """\n    return 1\n',
    'def f():\n    """Single line."""\n    return 1\n',
    GOOGLE_SECTIONS,
    NUMPY_SECTIONS,
    "x = 1  # radius\n",
    "# lone note\nx = 1\n",
    "# note\n\n# separated note\nx = 1\n",
    "x = 1  # a\ny = 2  # b\n",
    "def f():\n    return 1\n",
]


@pytest.mark.parametrize("content", VERBOSE)
def test_blocks_verbose(content, monkeypatch, capsys):
    assert denied(run(write("m.py", content), monkeypatch, capsys))


@pytest.mark.parametrize("content", TERSE)
def test_allows_terse(content, monkeypatch, capsys):
    assert run(write("m.py", content), monkeypatch, capsys) == ""


def test_ignores_non_python_files(monkeypatch, capsys):
    assert run(write("notes.md", "# a\n# b\n# c\n"), monkeypatch, capsys) == ""


def test_pyi_scanned(monkeypatch, capsys):
    assert denied(run(write("m.pyi", "# a\n# b\n"), monkeypatch, capsys))


def test_edit_flags_new_string(monkeypatch, capsys):
    payload = {
        "tool_name": "Edit",
        "tool_input": {"file_path": "m.py", "old_string": "a", "new_string": "    # a\n    # b\n"},
    }
    assert denied(run(payload, monkeypatch, capsys))


def test_edit_allows_clean_new_string(monkeypatch, capsys):
    payload = {
        "tool_name": "Edit",
        "tool_input": {"file_path": "m.py", "old_string": "a", "new_string": "y = 1  # radius\n"},
    }
    assert run(payload, monkeypatch, capsys) == ""


def test_multiedit_flags_any_edit(monkeypatch, capsys):
    payload = {
        "tool_name": "MultiEdit",
        "tool_input": {
            "file_path": "m.py",
            "edits": [{"new_string": "a = 1  # ok"}, {"new_string": "# a\n# b\n"}],
        },
    }
    assert denied(run(payload, monkeypatch, capsys))


def test_notebook_scanned_as_python(monkeypatch, capsys):
    payload = {
        "tool_name": "NotebookEdit",
        "tool_input": {"notebook_path": "n.ipynb", "new_source": "# a\n# b\n"},
    }
    assert denied(run(payload, monkeypatch, capsys))


def test_unknown_tool_allows(monkeypatch, capsys):
    assert run({"tool_name": "Bash", "tool_input": {"command": "ls"}}, monkeypatch, capsys) == ""


def test_boundary_three_description_lines_allowed(monkeypatch, capsys):
    content = 'def f():\n    """Summary.\n\n    one\n    two\n    three\n    """\n    return 1\n'
    assert run(write("m.py", content), monkeypatch, capsys) == ""


def test_four_description_lines_blocked(monkeypatch, capsys):
    content = (
        'def f():\n    """Summary.\n\n'
        "    one\n    two\n    three\n    four\n"
        '    """\n    return 1\n'
    )
    assert denied(run(write("m.py", content), monkeypatch, capsys))


def test_long_sections_do_not_count(monkeypatch, capsys):
    assert run(write("m.py", GOOGLE_SECTIONS), monkeypatch, capsys) == ""
    assert run(write("m.py", NUMPY_SECTIONS), monkeypatch, capsys) == ""


def test_long_description_before_section_blocked(monkeypatch, capsys):
    content = (
        'def add(a, b):\n    """Summary.\n\n    one\n    two\n    three\n    four\n\n'
        '    Args:\n        a: x.\n    """\n    return a + b\n'
    )
    assert denied(run(write("m.py", content), monkeypatch, capsys))


def test_blank_line_breaks_comment_run(monkeypatch, capsys):
    assert run(write("m.py", "# a\n\n# b\n"), monkeypatch, capsys) == ""


def test_truncates_to_eight_violations(monkeypatch, capsys):
    content = "".join(f"x{i} = {i}\n# a{i}\n# b{i}\n" for i in range(20))
    reason = json.loads(run(write("m.py", content), monkeypatch, capsys))
    assert reason["hookSpecificOutput"]["permissionDecisionReason"].count(" line ") == 8


def test_malformed_stdin_allows(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert min_comments.main() == 0
    assert capsys.readouterr().out.strip() == ""


def test_end_to_end_subprocess():
    proc = subprocess.run(
        [sys.executable, HOOK],
        input=json.dumps(write("m.py", "# a\n# b\n")),
        capture_output=True,
        text=True,
        check=True,
    )
    assert denied(proc.stdout.strip())


def patch(*body):
    return "\n".join(("*** Begin Patch",) + body + ("*** End Patch",))


def run_patch(text, tmp_path, monkeypatch, capsys):
    return run(hooktest.codex_patch(text, tmp_path), monkeypatch, capsys)


def detail(out):
    return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]


def test_patch_add_file_scanned_whole(tmp_path, monkeypatch, capsys):
    out = run_patch(
        patch("*** Add File: m.py", "+x = 1", "+# a", "+# b"), tmp_path, monkeypatch, capsys
    )
    assert "m.py line 2: 2 consecutive comment lines (2-3)" in detail(out)


def test_patch_add_terse_file_allowed(tmp_path, monkeypatch, capsys):
    text = patch("*** Add File: m.py", "+x = 1  # radius", "+", "+# note")
    assert run_patch(text, tmp_path, monkeypatch, capsys) == ""


def test_patch_update_hunks_scanned_separately(tmp_path, monkeypatch, capsys):
    text = patch(
        "*** Update File: m.py",
        "@@ def f():",
        "     x = 1",
        "+    # a",
        "@@ def g():",
        "     y = 2",
        "-    # old",
        "+    # b",
        "+    # c",
    )
    reason = detail(run_patch(text, tmp_path, monkeypatch, capsys))
    assert "m.py#1 line 2: 2 consecutive comment lines" in reason
    assert "m.py#0" not in reason


def test_patch_update_new_side_includes_context(tmp_path, monkeypatch, capsys):
    text = patch("*** Update File: m.py", "@@", " # kept", "+# added")
    assert "m.py#0 line 1" in detail(run_patch(text, tmp_path, monkeypatch, capsys))


def test_patch_removed_lines_ignored(tmp_path, monkeypatch, capsys):
    text = patch("*** Update File: m.py", "@@", "-# a", "-# b", "+x = 1")
    assert run_patch(text, tmp_path, monkeypatch, capsys) == ""


def test_patch_move_uses_destination_suffix(tmp_path, monkeypatch, capsys):
    hunk = ("@@", "+# a", "+# b")
    to_py = patch("*** Update File: notes.txt", "*** Move to: m.py", *hunk)
    assert "m.py#0" in detail(run_patch(to_py, tmp_path, monkeypatch, capsys))
    to_txt = patch("*** Update File: m.py", "*** Move to: notes.txt", *hunk)
    assert run_patch(to_txt, tmp_path, monkeypatch, capsys) == ""


def test_patch_delete_and_non_python_allowed(tmp_path, monkeypatch, capsys):
    text = patch("*** Delete File: m.py", "*** Add File: notes.md", "+# a", "+# b")
    assert run_patch(text, tmp_path, monkeypatch, capsys) == ""


def test_patch_malformed_allowed(tmp_path, monkeypatch, capsys):
    unterminated = "*** Begin Patch\n*** Add File: m.py\n+# a\n+# b\n"
    assert run_patch(unterminated, tmp_path, monkeypatch, capsys) == ""
    bad_line = patch("*** Add File: m.py", "+# a", "# b")
    assert run_patch(bad_line, tmp_path, monkeypatch, capsys) == ""
