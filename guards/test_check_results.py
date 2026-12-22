"""Reuse local results only for the tested tree and interpreter."""

from pathlib import Path
import os

import pytest
from pysayme import gate

import check_results
import partial_scan
import pre_push
from hooktest import git, stage
from test_pre_push import commit, update


@pytest.fixture(name="checkout")
def checkout_fixture(repo, monkeypatch):
    monkeypatch.chdir(repo)
    commit(repo, "app.py", "pass\n")
    return repo


@pytest.mark.parametrize(
    "args",
    [
        "pytest -k slow --strain",
        "pytest --strain tests/a.py",
        "pytest --strain-warn-only --strain",
        "pysayme check --behaviour src",
        "pytest -n auto",
    ],
)
def test_partial(args):
    assert check_results.start(args.split()) is None


@pytest.mark.parametrize(
    ("command", "marker"),
    [
        (
            "pytest --strain -n auto --dist=worksteal --cov=app --cov-branch --cov-context=test",
            "pyteastrainer: RED",
        ),
        ("pysayme check --behaviour", gate.HOW),
    ],
)
def test_failure_blocks_only_tested_tree(checkout, monkeypatch, command, marker):
    before = check_results.start(command.split())
    log = checkout / ".git/check.log"
    log.write_text(marker)
    check_results.finish(before, 1, log, 0)
    tip = check_results.commits.git(".", "rev-parse", "HEAD", text=True).strip()
    data = update(tip)
    assert pre_push.main(["origin"], data) == 1
    with monkeypatch.context() as changed:
        changed.setenv("PYTHONPATH", "other")
        assert pre_push.main(["origin"], data) == 0
    newer = commit(checkout, "app.py", "print(1)\n")
    assert pre_push.main(["origin"], update(newer, tip)) == 0
    assert pre_push.main(["origin"], data) == 1
    git(checkout, "checkout", "-q", tip)
    check_results.finish(before, 0, log, 0)
    assert pre_push.main(["origin"], data) == 0


def test_incomplete_and_dirty(checkout, monkeypatch):
    args = ["pytest", "--strain"]
    log = checkout / ".git/log"
    log.write_bytes(b"pyteastrainer: RED\npyteastrainer: RED (warn only)\n")
    before = check_results.start(args)
    check_results.finish(before, 1, log, 19)
    check_results.finish(before, 2, log, 0)
    assert not before[0].exists()
    stage(checkout, "app.py", "pass\npass\n")
    check_results.finish(before, 0, log, 0)
    assert not before[0].exists()
    (checkout / "app.py").write_text("pass")
    assert check_results.start(args) is None
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k one")
    assert check_results.full_check(args) is None


def test_project_scope(checkout, monkeypatch, capsys):
    (checkout / "pyproject.toml").write_text(
        '[tool.pysayme]\nroots=["src"]\ndists=["pytest"]\n[tool.pysayme.allow]\nknown="existing"'
    )

    def report(cfg):
        assert cfg.roots == ["src/a.py"] and cfg.behaviour and not cfg.trace
        return {"new": "matching code", "known": "ignored"}

    monkeypatch.setattr(gate, "report", report)
    partial_scan.advise(["src/a.py", "elsewhere.py"])
    assert capsys.readouterr().err == "agent-guards warning: matching code\n"
    files = {Path("src/a.py"), Path("app.py")}
    assert partial_scan.projects(checkout, files, {Path(".")}) == {}
    assert partial_scan.projects(checkout, files, set()) == {Path("."): ["app.py", "src/a.py"]}


def test_advisory_timeout(checkout, capsys, monkeypatch):
    (checkout / "pyproject.toml").write_text("[tool.pysayme]")
    args = (checkout, {Path("app.py")}, os.environ, set())
    assert partial_scan.scan(*args, 0.000001) == 0
    assert "budget exhausted" in capsys.readouterr().err
    monkeypatch.setenv("PATH", "")
    partial_scan.scan(*args, 1)
    assert "install pysayme" in capsys.readouterr().err
    (checkout / "pyproject.toml").write_text("invalid!")
    partial_scan.scan(*args, 1)
    assert "skipped" in capsys.readouterr().err
