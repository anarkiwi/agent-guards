import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

import builder

SCRIPT = Path(__file__).with_name("builder.py")
HOSTS = {
    "amd.test": ["127.0.1.1", "fd00::5", "10.67.0.1"],
    "arm.test": ["192.0.2.9"],
    "v6.test": ["fd00::9"],
    "local.test": ["127.0.0.1"],
    "192.0.2.7": ["192.0.2.7"],
}


@pytest.fixture(autouse=True)
def environment(monkeypatch, tmp_path):
    for var in ("BUILDX_CONFIG", "DOCKER_CONFIG", builder.NAME_VAR, builder.INSTANCE_VAR):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def getaddrinfo(name, *_args, **_kwargs):
        if name not in HOSTS:
            raise socket.gaierror(name)
        return [(None, None, None, "", (address, 0)) for address in HOSTS[name]]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def define(tmp_path, endpoints, name="finf-build"):
    certs = tmp_path / "certs"
    certs.mkdir(exist_ok=True)
    opts = {opt: str(certs / f"{opt}.pem") for opt in builder.TLS_OPTS}
    for file in opts.values():
        Path(file).write_text("x", encoding="utf-8")
    nodes = [{"Endpoint": f"tcp://{e}:5003", "DriverOpts": opts} for e in endpoints]
    path = builder.instance_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"Name": name, "Driver": "remote", "Nodes": nodes}), "utf-8")
    return certs


def options(args, flag):
    return [value for key, value in zip(args, args[1:]) if key == flag]


def test_args_carry_definition_certificates_group_and_addresses(tmp_path):
    certs = define(tmp_path, ["amd.test", "arm.test", "v6.test", "arm.test"])
    args = builder.run_args("finf-build")
    env = dict(value.split("=", 1) for value in options(args, "-e"))
    assert env[builder.NAME_VAR] == "finf-build"
    assert json.loads(env[builder.INSTANCE_VAR])["Driver"] == "remote"
    assert options(args, "-v") == [f"{certs}:{certs}:ro"]
    assert options(args, "--group-add") == [str(os.stat(certs / "key.pem").st_gid)]
    assert options(args, "--add-host") == [
        "amd.test:10.67.0.1",
        "arm.test:192.0.2.9",
        "v6.test:fd00::9",
    ]


@pytest.mark.parametrize("endpoint", ["local.test", "gone.test", "192.0.2.7"])
def test_endpoints_left_to_the_container_get_no_host_entry(tmp_path, endpoint):
    define(tmp_path, [endpoint])
    args = builder.run_args("finf-build")
    assert args and not options(args, "--add-host")


def test_endpoint_without_a_host_name(tmp_path):
    assert builder.host_entry("unix:///run/buildkit.sock") is None
    assert not builder.run_args("")
    assert not list(tmp_path.iterdir())


def test_absent_builder_is_silent(capsys):
    assert not builder.run_args("finf-build")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("content", ["not json", "{}", '{"Nodes": [1]}', '{"Nodes": 3}'])
def test_unusable_definition_is_reported(capsys, content):
    path = builder.instance_path("finf-build")
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert not builder.run_args("finf-build")
    assert "not passed in" in capsys.readouterr().err


def test_missing_certificate_is_reported(tmp_path, capsys):
    certs = define(tmp_path, ["arm.test"])
    (certs / "key.pem").unlink()
    assert not builder.run_args("finf-build")
    assert "key.pem is missing" in capsys.readouterr().err


@pytest.mark.parametrize(
    "var, sub", [("BUILDX_CONFIG", "instances"), ("DOCKER_CONFIG", "buildx/instances")]
)
def test_instance_path_follows_buildx(monkeypatch, tmp_path, var, sub):
    monkeypatch.setenv(var, str(tmp_path / "conf"))
    assert builder.instance_path("b") == tmp_path / "conf" / sub / "b"


def test_seed_writes_what_args_passed_in(monkeypatch, tmp_path, capsys):
    define(tmp_path, ["arm.test"])
    assert builder.main(["args"]) == 0
    args = capsys.readouterr().out.split("\0")[:-1]
    for value in options(args, "-e"):
        monkeypatch.setenv(*value.split("=", 1))
    host = builder.instance_path("finf-build").read_text(encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "container"))
    assert builder.main(["seed"]) == 0
    seeded = builder.instance_path("finf-build")
    assert seeded.is_relative_to(tmp_path / "container")
    assert json.loads(seeded.read_text(encoding="utf-8")) == json.loads(host)
    assert seeded.stat().st_mode & 0o777 == 0o600


def test_seed_without_a_builder_writes_nothing(tmp_path):
    assert builder.main(["seed"]) == 0
    assert not (tmp_path / "home").exists()


def test_seed_reports_an_unwritable_config(monkeypatch, tmp_path, capsys):
    (tmp_path / "file").write_text("", encoding="utf-8")
    monkeypatch.setenv("BUILDX_CONFIG", str(tmp_path / "file"))
    monkeypatch.setenv(builder.NAME_VAR, "finf-build")
    monkeypatch.setenv(builder.INSTANCE_VAR, "{}")
    assert builder.main(["seed"]) == 0
    assert "not set up" in capsys.readouterr().err


def test_named_builder_and_usage(tmp_path, capsys):
    define(tmp_path, ["arm.test"], name="other")
    assert builder.main(["args", "other"]) == 0
    assert "AGENT_BUILDER_NAME=other" in capsys.readouterr().out
    assert builder.main(["args"]) == 0
    assert capsys.readouterr().out == ""
    assert builder.main(["bogus"]) == 2


def test_runs_from_standard_input(tmp_path):
    """Launchers pipe the script out of an image into the host's python3."""
    done = subprocess.run(
        [sys.executable, "-I", "-", "args"],
        input=SCRIPT.read_bytes(),
        env={"HOME": str(tmp_path)},
        capture_output=True,
        check=True,
    )
    assert done.stdout == done.stderr == b""
