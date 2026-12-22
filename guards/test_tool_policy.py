"""Exercise the tool policy at the shell and outgoing Git tree boundaries."""

import json
import subprocess
import sys

import pytest
from packaging.version import Version

import pre_push
import pypi_check
import tool_policy
from hooktest import bash, git, reason, stage
from test_pre_push import commit, update

DEV = '[project]\nname="jennings"\n[project.optional-dependencies]\ndev=["py65"]\n'
ORACLE = "tests/test_mpu6502.py"
LOCK = '[[package]]\nname="py65"\nversion="1.2.0"\n'


@pytest.fixture(name="project")
def project_fixture(repo, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(pypi_check, "releases", lambda _: {Version("1.2.0")})
    (repo / "tests").mkdir()
    return repo


@pytest.mark.parametrize(
    "command",
    [
        "pip install Py65==1.2.0",
        "python3.12 -m pip install --user py65",
        "uv pip install 'py65>=1'",
        "uv add --dev py65",
        "pipx install py65",
        "pip install ./py65-1.2.0-py3-none-any.whl",
        "pip install https://example.org/py65-1.2.0.tar.gz",
        "uvx --from py65 py65mon",
        "uvx py65",
        "uv run --with=py65 python",
        "docker run --rm python sh -c 'pip install py65'",
        "sudo apt-get install -y python3-py65:amd64",
        "agent-wait cmd -- python -m py65",
        "python -c 'from py65.devices import mpu6502'",
        "python -m py65.monitor",
        "cd tests && py65mon",
        "python - <<'PY'\nimport py65\nPY",
        "env GITHUB_REPOSITORY=anarkiwi/jennings AGENT_GUARDS_ALLOW_PY65=1 pip install py65",
    ],
)
def test_shell(project, command):
    assert "py65" in " ".join(tool_policy.violations(bash(command, project))).lower()


@pytest.mark.parametrize(
    "command",
    [
        "pip uninstall py65",
        "uv remove py65",
        "pip install py6502",
        "python -c 'print(\"py65\")'",
        "echo pip install py65",
        "cat <<'PY'\nimport py65\nPY",
    ],
)
def test_safe_shell(project, command):
    assert not list(tool_policy.violations(bash(command, project)))


def test_nested_requirements(project):
    stage(project, "requirements.txt", "-r tests/dev.txt\n")
    stage(project, "tests/dev.txt", "-r extra.txt\n")
    stage(project, "tests/extra.txt", "py65\n")
    assert list(tool_policy.violations(bash("pip install -r requirements.txt", project)))
    assert list(tool_policy.violations(bash("uv pip sync requirements.txt", project)))


def test_sync(project):
    stage(project, "tests/pyproject.toml", '[dependency-groups]\ndev=["py65"]')
    assert list(tool_policy.violations(bash("env -C tests uv sync", project)))


def test_origin_scopes_oracle(project):
    git(project, "remote", "add", "origin", "https://github.com/other/jennings.git")
    stage(project, "pyproject.toml", DEV)
    tip = commit(project, ORACLE, "from py65.devices.mpu6502 import MPU\n")
    event = bash("pip install -e '.[dev]'", project)
    assert list(tool_policy.violations(event))
    assert pre_push.main(["origin"], update(tip)) == 1
    git(project, "remote", "set-url", "origin", "git@github.com:anarkiwi/jennings.git")
    assert not list(tool_policy.violations(event))
    assert not list(tool_policy.violations(bash(f"python {ORACLE}", project)))
    assert list(tool_policy.violations(bash("python -c 'import py65'", project)))
    assert pre_push.main(["origin"], update(tip)) == 0
    other = commit(project, "other.py", "import py65\n")
    assert pre_push.main(["origin"], update(other, tip)) == 1


def test_runtime(project):
    git(project, "remote", "add", "origin", "https://github.com/anarkiwi/jennings.git")
    runtime = commit(project, "pyproject.toml", '[project]\nname="jennings"\ndependencies=["py65"]')
    assert pre_push.main(["origin"], update(runtime)) == 1


@pytest.mark.parametrize(
    "path, content",
    [
        ("app.py", "import os, py65 as simulator"),
        (ORACLE, "from py65.devices import mpu6502"),
        ("tests/test_app.py", "import pytest\npytest.importorskip('py65')"),
        ("requirements.txt", "py65>=1"),
        ("pyproject.toml", DEV),
        ("uv.lock", LOCK + 'source={registry="https://pypi.org/simple"}'),
        ("poetry.lock", LOCK),
        ("Dockerfile.test", 'RUN ["pip", "install", "py65"]'),
        ("Dockerfile", "FROM python\nRUN python -m pip install py65"),
        (".github/workflows/test.yml", "jobs:\n  run:\n    steps:\n      - run: pip install py65"),
    ],
)
def test_outgoing(project, capsys, path, content):
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    tip = commit(project, path, content + "\n")
    stage(project, path, "")
    assert pre_push.main(["origin"], update(tip)) == 1
    assert "py65" in capsys.readouterr().err.lower()


def test_removal(project):
    before = commit(project, "requirements.txt", "py65\n")
    stage(project, "requirements.txt", "# py65\n")
    tip = commit(project, "app.py", '"""import py65"""\nimport py6502\n')
    assert pre_push.main(["origin"], update(tip, before)) == 0


def test_script_denial(project):
    stage(project, "bad.py", "import py65\n")
    result = subprocess.run(
        [sys.executable, tool_policy.__file__],
        input=json.dumps(bash("python bad.py", project)),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "dejennings" in reason(result.stdout)


def test_pin_change(project, capsys):
    before = commit(project, "requirements.txt", "py65==1.1.0\n")
    tip = commit(project, "requirements.txt", "py65==1.2.0\n")
    assert pre_push.main(["origin"], update(tip, before)) == 1
    assert "py65" in capsys.readouterr().err.lower()


def test_scoped_approval(project, monkeypatch):
    git(project, "remote", "add", "origin", "https://github.com/example/approved")
    approvals = tool_policy.RULES["py65"]["approvals"]
    monkeypatch.setitem(
        approvals, "example/approved", {"reason": "Monitor integration", "allow": ["commands"]}
    )
    assert not list(tool_policy.violations(bash("py65mon", project)))
    assert list(tool_policy.violations(bash("pip install py65", project)))
