"""Tests for the docker_mount_guard PreToolUse guard."""

import io
import json
import subprocess
import sys
import uuid

import pytest

import docker_mount_guard
import hooktest
from hooktest import bash, reason


@pytest.fixture(name="scratch")
def scratch_fixture(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    (root / "exists").mkdir(parents=True)
    monkeypatch.setattr(docker_mount_guard, "SCRATCH", str(root))
    return root


def run(payload, monkeypatch, capsys):
    return hooktest.drive(docker_mount_guard.main, payload, monkeypatch, capsys)


@pytest.mark.parametrize(
    "command",
    [
        "docker run -v M:/t img",
        "docker run --volume M:/t img",
        "docker run --volume=M:/t:ro img",
        "docker run -itv M:/t img",
        "docker run -it -v M:/t img sh",
        "docker container create -v M:/t img",
        "docker container run -dv M:/t img",
        "docker -H tcp://x run -v M:/t img",
        "docker --context=foo run --rm -v M:/t img",
        "cd SCRATCH && docker run -v ./missing:/t img",
        "docker run -e X=1 -w /w -v M:/t img",
        "/usr/bin/docker run -v M:/t img",
        "docker run -v E:/a img && docker run -v M:/b img",
        "sudo -u root DOCKER_HOST=x timeout 60 docker run -v M:/t img",
        "docker run -v E:/a img\ndocker run -v M:/b img",
    ],
)
def test_missing_source_denied(scratch, command, monkeypatch, capsys):
    missing = scratch / "missing"
    command = (
        command.replace("SCRATCH", str(scratch))
        .replace("M:", f"{missing}:")
        .replace("E:", f"{scratch / 'exists'}:")
    )
    detail = reason(run(bash(command, scratch), monkeypatch, capsys))
    assert f"  {missing}\n" in detail
    assert str(scratch / "exists") not in detail
    assert "--mount type=bind" in detail
    assert "gitignored" in detail


@pytest.mark.parametrize(
    "command",
    [
        "docker run -v E:/t img",
        "docker run -v ./exists:/t img",
        "docker run -v cache:/t img",
        "docker run -v /t img",
        "docker run -v O:/t img",
        "docker run --mount type=bind,source=M,target=/t img",
        "docker run img sh -v M:/t",
        "docker run --entrypoint sh img -c 'x'",
        "docker run --name -v img",
        "docker run -- img -v M:/t",
        "docker run -v '$PWD/x:/t' img",
        "docker run -v",
        "docker run --volume",
        "docker build -v M:/t .",
        "docker ps",
        "docker -H",
        "echo docker run -v M:/t",
        "docker run -v M:/t 'unterminated",
    ],
)
def test_allowed(scratch, tmp_path, command, monkeypatch, capsys):
    command = (
        command.replace("M:", f"{scratch / 'missing'}:")
        .replace("M,", f"{scratch / 'missing'},")
        .replace("E:", f"{scratch / 'exists'}:")
        .replace("O:", f"{tmp_path / 'outside'}:")
    )
    assert run(bash(command, scratch), monkeypatch, capsys) == ""


def test_relative_parent_source(scratch, monkeypatch, capsys):
    cwd = scratch / "exists"
    assert run(bash("docker run -v ..:/t img", cwd), monkeypatch, capsys) == ""
    assert reason(run(bash("docker run -v ../gone:/t img", cwd), monkeypatch, capsys))


def test_dangling_symlink_denied(scratch, monkeypatch, capsys):
    (scratch / "link").symlink_to(scratch / "target")
    detail = reason(run(bash("docker run -v ./link:/t img", scratch), monkeypatch, capsys))
    assert str(scratch / "target") in detail


def test_repeated_source_listed_once(scratch, monkeypatch, capsys):
    command = "docker run -v ./gone:/a -v ./gone:/b img"
    detail = reason(run(bash(command, scratch), monkeypatch, capsys))
    assert detail.count(str(scratch / "gone")) == 1


@pytest.mark.usefixtures("scratch")
def test_non_bash_and_bad_payload_allowed(monkeypatch, capsys):
    payload = {"tool_name": "Write", "tool_input": {"file_path": "docker run -v /x:/t img"}}
    assert run(payload, monkeypatch, capsys) == ""
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert docker_mount_guard.main() == 0
    assert capsys.readouterr().out == ""


def test_script_entrypoint(tmp_path):
    missing = f"/scratch/docker-mount-guard-test-{uuid.uuid4().hex}"
    payload = bash(f"docker run -v {missing}:/t img", tmp_path)
    proc = subprocess.run(
        [sys.executable, docker_mount_guard.__file__],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert missing in reason(proc.stdout)


def test_codex_relative_source_resolved_against_call_cwd(scratch, monkeypatch, capsys):
    payload = hooktest.codex_bash(
        "docker run -v ./missing:/t img", scratch, workspace_roots=[str(scratch / "exists")]
    )
    assert f"  {scratch / 'missing'}\n" in reason(run(payload, monkeypatch, capsys))
    present = hooktest.codex_bash("docker run -v ./exists:/t img", scratch)
    assert run(present, monkeypatch, capsys) == ""
