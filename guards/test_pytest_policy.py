"""Enforce xdist on GitHub Actions commands at the pushed revision."""

import pytest

import pre_push
import pytest_policy
from hooktest import stage
from test_pre_push import commit, update

FLOW = ".github/workflows/check.yaml"


@pytest.fixture(name="project")
def project_fixture(repo, monkeypatch):
    monkeypatch.chdir(repo)
    (repo / ".github/workflows").mkdir(parents=True)
    return repo


def workflow(project, command):
    return commit(project, FLOW, f"jobs:\n  test:\n    steps:\n      - run: {command}\n")


@pytest.mark.parametrize(
    "command",
    [
        "pytest",
        "docker run --rm -e X=1 img python -m pytest -n auto",
        "uv run --frozen --group dev pytest",
        "python3.12 -m pytest -n auto",
        "uv run pytest -n4 --dist load",
        "poetry run pytest --dist=worksteal",
        "pytest -n auto --dist=worksteal --dist load",
        "pip install pytest && .venv/bin/pytest -q",
    ],
)
def test_refuse(project, command, capsys):
    tip = workflow(project, command)
    stage(project, FLOW, "jobs: {}")
    assert pre_push.main(["origin"], update(tip)) == 1
    assert f"{FLOW} job test step 1" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "pip install pytest pytest-xdist",
        "pytest --collect-only",
        "pytest -n0",
        "pytest -p no:xdist",
        "uv run python -m pytest --numprocesses=auto --dist worksteal",
        "PYTEST_ADDOPTS='-n auto --dist=worksteal' pytest",
        "pytest -n 2 --dist=worksteal -- --dist=load",
    ],
)
def test_allow(project, command):
    pytest_policy.verify(workflow(project, command))


def test_config_precedence(project):
    (project / "lib").mkdir()
    stage(
        project, "pyproject.toml", '[tool.pytest.ini_options]\naddopts="-n auto --dist=worksteal"'
    )
    tip = workflow(project, "cd lib && pytest")
    pytest_policy.verify(tip)
    shadow = commit(project, "lib/pytest.ini", "[pytest]\naddopts = -n auto")
    with pytest.raises(ValueError, match="worksteal"):
        pytest_policy.verify(shadow)
    pytest_policy.verify(workflow(project, "pytest -c lib/pytest.ini --dist=worksteal"))
    with pytest.raises(ValueError, match="worksteal"):
        pytest_policy.verify(workflow(project, "pytest -o addopts="))


def test_env_and_directory(project):
    (project / "lib").mkdir()
    stage(project, "lib/pytest.toml", '[pytest]\naddopts=["-n", "auto"]')
    tip = commit(
        project,
        FLOW,
        """
env:
  PYTEST_ADDOPTS: --dist=load
jobs:
  suite:
    defaults:
      run:
        working-directory: lib
    steps:
      - run: pytest
        env:
          PYTEST_ADDOPTS: --dist=worksteal
""",
    )
    pytest_policy.verify(tip)


def test_config_ancestor(project):
    (project / "lib").mkdir()
    stage(project, "lib/pyproject.toml", "[project]")
    stage(project, "setup.cfg", "[tool:pytest]\naddopts=-nauto --dist=worksteal")
    pytest_policy.verify(workflow(project, "cd lib && pytest"))
