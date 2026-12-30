"""Exercise audit selection, execution and isolation on real outgoing trees."""

import os

import pytest

import pre_push
import precision_audit
from hooktest import git, shim, stage
from test_pre_push import commit, update

PROJECT = precision_audit.PROJECT
CONFIG = """[tool.gateburner]
audit_paths = ["dsp", "spec[1]"]
audit_tests = ["test_audit.py::test_precision"]
"""


@pytest.fixture(name="project")
def project_fixture(repo, monkeypatch):
    monkeypatch.chdir(repo)
    (repo / "dsp").mkdir()
    stage(repo, "dsp/input", "good")
    stage(repo, "test_audit.py", "def test_precision(): pass\n")
    return repo, commit(repo, PROJECT, CONFIG)


def test_audit_outgoing_snapshot(project, tmp_path, monkeypatch, capfd):
    repo, good = project
    bad = commit(repo, "dsp/input", "bad")
    stage(repo, "dsp/input", "uncommitted")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setenv("PYTHONPATH", str(repo))
    shim(
        tmp_path / "python",
        """
        if [ "$1 $2" = "-I -c" ]; then echo 0.11.0; exit; fi
        test "$*" = "-I -m gateburner audit" || exit 2
        test -z "$PYTEST_ADDOPTS$PYTHONPATH$GIT_DIR" || exit 3
        echo "auditing $(cat dsp/input)" >&2
        grep -qx good dsp/input
        """,
    )
    assert pre_push.main(["origin"], update(bad, good)) == 1
    assert "auditing bad" in capfd.readouterr().err
    assert pre_push.main(["origin"], update(good)) == 0
    assert "auditing good" in capfd.readouterr().err
    assert (repo / "dsp/input").read_text() == "uncommitted"


def test_audit_paths(project):
    repo, base = project
    unrelated = commit(repo, "spec1", "unrelated")
    assert not precision_audit.required(base, unrelated)
    literal = commit(repo, "spec[1]", "literal")
    assert precision_audit.required(unrelated, literal)
    git(repo, "mv", "dsp/input", "other")
    moved = commit(repo, "README", "data moved")
    assert precision_audit.required(literal, moved)
    test = commit(repo, "test_audit.py", "pass\n")
    assert precision_audit.required(moved, test)
    device = commit(repo, PROJECT, CONFIG + 'audit_cuda_tests = ["test_device.py::test_device"]')
    assert precision_audit.required(test, device)
    assert precision_audit.required(device, commit(repo, "test_device.py", "pass\n"))


def test_shared_tip(project):
    repo, base = project
    changed = commit(repo, "dsp/input", "changed")
    tip = commit(repo, "README", "docs only")
    docs = update(tip, changed)
    more = update(tip, base, "refs/heads/more")
    assert not pre_push.updates(docs, "origin")[0][tip].audit
    for data in [more + docs, docs + more]:
        assert pre_push.updates(data, "origin")[0][tip].audit


@pytest.mark.parametrize(
    "config",
    [
        "[project]",
        "[tool.gateburner]",
        "tool.gateburner = 1",
        "tool = 1",
        CONFIG.partition("audit_tests")[0],
        CONFIG.replace('["dsp", "spec[1]"]', "[]"),
        CONFIG.replace('"dsp"', "2"),
        CONFIG.replace("dsp", "../outside"),
        CONFIG.replace("test_audit.py", "/tmp/test.py"),
        CONFIG.replace("test_audit.py", "--collect-only"),
    ],
)
def test_cannot_drop_audit(project, config):
    repo, base = project
    tip = commit(repo, PROJECT, config)
    assert pre_push.main(["origin"], update(tip, base)) == 1


def test_require_runtime(project, tmp_path, monkeypatch, capfd):
    repo, base = project
    tip = commit(repo, "dsp/input", "new")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert pre_push.main(["origin"], update(tip, base)) == 1
    assert "python" in capfd.readouterr().err
    shim(tmp_path / "python", "echo 0.10.0")
    assert pre_push.main(["origin"], update(tip, base)) == 1
    assert "gateburner>=" in capfd.readouterr().err


def test_widen_then_narrow(project, capfd):
    repo, _ = project
    stage(repo, "dsp/__init__.py", "")
    stage(
        repo,
        "test_audit.py",
        "from dsp import kernel\n"
        "import numpy as np\n"
        "def test_precision():\n"
        "    assert kernel.ratio(np.array([1], dtype=np.int64))[0] == 1\n",
    )
    single = "def ratio(data):\n    return data.astype('float32') / data.astype('float32')\n"
    wide = "def ratio(data):\n    return (data / data).astype('float32')\n"
    good = commit(repo, "dsp/kernel.py", single)
    bad = commit(repo, "dsp/kernel.py", wide)
    stage(repo, "dsp/kernel.py", single)
    assert pre_push.main(["origin"], update(good)) == 0
    capfd.readouterr()
    assert pre_push.main(["origin"], update(bad, good)) == 1
    assert "wide intermediate float64" in capfd.readouterr().out
