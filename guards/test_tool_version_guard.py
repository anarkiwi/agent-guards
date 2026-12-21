"""Tests for the tool_version_guard PreToolUse guard."""

import json
import os
import subprocess
import sys

import pytest

import ci_versions
import hooktest
import tool_version_guard
from hooktest import bash, reason, shim

WORKFLOW = """\
jobs:
  guards:
    defaults:
      run:
        working-directory: guards
    steps:
      - run: pip install black==26.3.1 pylint==4.2.0
      - run: black --check . && pylint ./*.py
  tools:
    steps:
      - run: pip install black==26.12.0
      - run: black --check .
        working-directory: tools
"""


@pytest.fixture(name="ci")
def ci_fixture(repo, tmp_path, monkeypatch):
    """The repo with CI pinning black and pylint per directory, and fake local tools."""
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text(WORKFLOW)
    for name in ("guards", "tools", "docs"):
        (repo / name).mkdir()
        (repo / name / "a.py").write_text("")
    local(tmp_path, monkeypatch, black="26.3.1", pylint="4.2.0")
    return repo


def local(tmp_path, monkeypatch, **tools):
    """Put fake tools reporting the given versions first on PATH."""
    folder = tmp_path / "bin"
    folder.mkdir(exist_ok=True)
    for name, version in tools.items():
        shim(folder / name, f"echo '{name}, {version} (compiled: no)'")
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    ci_versions.installed.cache_clear()


def run(command, cwd, monkeypatch, capsys):
    return hooktest.drive(tool_version_guard.main, bash(command, cwd), monkeypatch, capsys)


@pytest.mark.parametrize(
    "command, where",
    [
        ("black --check .", "guards"),
        ("black --check guards/a.py", ""),
        ("cd guards && black .", ""),
        ("env -C guards black .", ""),
        ("sudo black -l 100 --check guards/missing/*.py", ""),
    ],
)
def test_black_other_than_ci_denied(ci, monkeypatch, capsys, command, where):
    local(ci.parent, monkeypatch, black="24.2.0")
    detail = reason(run(command, ci / where, monkeypatch, capsys))
    assert "black over guards" in detail and ": black 24.2.0 is installed but CI" in detail
    assert "uses black 26.3.1\n    fix: pip install black==26.3.1" in detail


def test_matching_versions_allowed(ci, monkeypatch, capsys):
    assert run("black --check . && pylint ./*.py", ci / "guards", monkeypatch, capsys) == ""


def test_pylint_through_python_module_is_judged(ci, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(ci_versions, "installed", seen.append)
    detail = reason(run("python3 -m pylint ./*.py", ci / "guards", monkeypatch, capsys))
    assert seen == [("python3", "-m", "pylint")]
    assert "pylint over guards: pylint is not installed but CI" in detail


def test_relative_tool_path_runs_from_cwd(ci, monkeypatch, capsys):
    shim(ci / "guards" / "black", "echo 'black, 26.12.0'")
    detail = reason(run("./black --check .", ci / "guards", monkeypatch, capsys))
    assert "black 26.12.0 is installed" in detail


def test_repo_root_run_judges_each_ci_directory_inside(ci, monkeypatch, capsys):
    detail = reason(run("black --check .", ci, monkeypatch, capsys))
    assert "black over tools: black 26.3.1 is installed" in detail
    assert "pip install black==26.12.0" in detail
    assert "over guards" not in detail


@pytest.mark.parametrize(
    "command, cwd",
    [
        ("black --check .", "docs"),
        ("black --version", "tools"),
        ("pylint --help", "tools"),
        ("pip install black==26.12.0 && black --check .", "tools"),
        ("sudo apt-get install -y black; black .", "tools"),
        ('cd "$DIR" && black .', ""),
        ("black --check /", "tools"),
        ("flake8 .", "tools"),
        ("ls", "tools"),
    ],
)
def test_allowed(ci, monkeypatch, capsys, command, cwd):
    assert run(command, ci / cwd, monkeypatch, capsys) == ""


def test_outside_a_repo_allowed(tmp_path, monkeypatch, capsys):
    local(tmp_path, monkeypatch, black="1.0")
    assert run("black .", tmp_path, monkeypatch, capsys) == ""


@pytest.mark.usefixtures("ci")
def test_non_bash_payload_allowed(monkeypatch, capsys):
    payload = {"tool_name": "Write", "tool_input": {"file_path": "a.py", "content": ""}}
    assert hooktest.drive(tool_version_guard.main, payload, monkeypatch, capsys) == ""


def test_end_to_end_subprocess(ci, tmp_path, monkeypatch):
    local(tmp_path, monkeypatch, black="24.2.0")
    proc = subprocess.run(
        [sys.executable, tool_version_guard.__file__],
        input=json.dumps(bash("black .", ci / "guards")),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "pip install black==26.3.1" in reason(proc.stdout.strip())
