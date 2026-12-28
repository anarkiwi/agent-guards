"""Tests for the build_guard PreToolUse guard."""

import importlib.util
import os

import pytest

import build_guard
import hooktest
from hooktest import bash, reason

REGISTRY = "registry.example:5000"
IMAGE = f"{REGISTRY}/app:1"
ON = "--builder shared"
PUSH = f"{ON} -t {IMAGE} --push ."
OTHER = "is not the required builder `shared`"
NONE = "selects no builder"
LEGACY = "`DOCKER_BUILDKIT=0` builds with the daemon's legacy builder"
LOCAL = "`--load` leaves the image only in a local daemon"
UNPUSHED = "no `--push`"


@pytest.fixture(name="run")
def run_fixture(tmp_path, monkeypatch, capsys):
    """Run the guard over a shell command in a session handed the builder `shared`."""
    monkeypatch.setenv(build_guard.NAME_VAR, "shared")
    for name in (build_guard.REGISTRY_VAR, build_guard.BUILDER_VAR, build_guard.LEGACY_VAR):
        monkeypatch.delenv(name, raising=False)
    return lambda command: hooktest.drive(
        build_guard.main, bash(command, tmp_path), monkeypatch, capsys
    )


@pytest.fixture(name="push")
def push_fixture(run, monkeypatch):
    """The same session at a site that also names a registry."""
    monkeypatch.setenv(build_guard.REGISTRY_VAR, REGISTRY)
    return run


def test_name_variable_is_the_one_the_launcher_passes():
    path = os.path.join(os.path.dirname(hooktest.HERE), "fleet", "builder.py")
    spec = importlib.util.spec_from_file_location("fleet_builder", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert build_guard.NAME_VAR == module.NAME_VAR


@pytest.mark.parametrize(
    "command, fixed",
    [
        ("docker build .", "BUILDX_BUILDER=shared docker build ."),
        ("docker build -t app:1 .", "BUILDX_BUILDER=shared docker build -t app:1 ."),
        ("docker image build .", "BUILDX_BUILDER=shared docker image build ."),
        ("docker builder build .", "BUILDX_BUILDER=shared docker builder build ."),
        ("docker buildx build --load .", "BUILDX_BUILDER=shared docker buildx build --load ."),
        ("docker buildx b .", "BUILDX_BUILDER=shared docker buildx b ."),
        ("docker buildx bake app", "BUILDX_BUILDER=shared docker buildx bake app"),
        ("docker buildx f", "BUILDX_BUILDER=shared docker buildx f"),
        ("docker build --check .", "BUILDX_BUILDER=shared docker build --check ."),
        ("docker build --call=outline .", "BUILDX_BUILDER=shared docker build --call=outline ."),
        ("docker compose build", "BUILDX_BUILDER=shared docker compose build"),
        (
            "docker compose -f prod.yml -p app build web",
            "BUILDX_BUILDER=shared docker compose -f prod.yml -p app build web",
        ),
        ("docker compose up -d --build", "BUILDX_BUILDER=shared docker compose up -d --build"),
        ("docker compose create --build", "BUILDX_BUILDER=shared docker compose create --build"),
        ("docker-compose build web", "BUILDX_BUILDER=shared docker-compose build web"),
        ("docker-compose up --build", "BUILDX_BUILDER=shared docker-compose up --build"),
        ("timeout 600 docker build .", "BUILDX_BUILDER=shared timeout 600 docker build ."),
        ("docker --context other build .", "BUILDX_BUILDER=shared docker --context other build ."),
        ("docker build 'a b'", "BUILDX_BUILDER=shared docker build 'a b'"),
        (
            "env BUILDX_BUILDER= docker build --build-arg BUILDX_BUILDER=x .",
            "BUILDX_BUILDER=shared env docker build --build-arg BUILDX_BUILDER=x .",
        ),
        ("BUILDX_BUILDER= docker build .", "BUILDX_BUILDER=shared docker build ."),
    ],
)
def test_build_selecting_no_builder_is_denied_with_its_fix(run, command, fixed):
    detail = reason(run(command))
    assert f"{NONE}, so it builds on the session's own Docker daemon: run `{fixed}`" in detail
    assert detail.count("\n  ") == 1
    assert "`docker buildx build --builder shared ...`" in detail
    assert "`BUILDX_BUILDER=shared` prefix" in detail
    assert build_guard.REGISTRY_VAR not in detail


@pytest.mark.parametrize(
    "command, why",
    [
        ("docker build --builder other .", f"builder `other` {OTHER}"),
        ("docker buildx build --builder=default .", f"builder `default` {OTHER}"),
        ("docker buildx --builder other build .", f"builder `other` {OTHER}"),
        ("docker buildx --builder shared build --builder other .", f"builder `other` {OTHER}"),
        ("docker buildx bake --builder other", f"builder `other` {OTHER}"),
        ("docker compose build --builder other", f"builder `other` {OTHER}"),
        ("BUILDX_BUILDER=default docker build .", f"builder `default` {OTHER}"),
        ("sudo env BUILDX_BUILDER=default docker build .", f"builder `default` {OTHER}"),
        ("BUILDX_BUILDER=shared docker build --builder other .", f"builder `other` {OTHER}"),
        ("BUILDX_BUILDER=other docker compose up --build", f"builder `other` {OTHER}"),
        ("docker build --builder $B .", f"builder `$B` {OTHER}"),
        (f"DOCKER_BUILDKIT=0 docker build {ON} .", LEGACY),
        (f"DOCKER_BUILDKIT=0 docker image build {ON} .", LEGACY),
        (f"DOCKER_BUILDKIT=0 docker builder build {ON} .", LEGACY),
        (f"env DOCKER_BUILDKIT=0 docker compose build {ON}", LEGACY),
        ("docker buildx use other", "`docker buildx use` switches"),
        ("docker builder use shared", "`docker buildx use` switches"),
        ("docker buildx create --use tcp://other.example:1234", "`docker buildx create --use`"),
        ("docker buildx create --name other --use=true", "`docker buildx create --use`"),
        ("docker buildx create --name shared --driver remote", "redefines the required builder"),
        ("docker buildx create --name=shared --append x", "redefines the required builder"),
        ("docker buildx create --name $AGENT_BUILDER_NAME", "redefines the required builder"),
        ("docker buildx rm shared", "`docker buildx rm` takes the required builder"),
        ("docker buildx rm -f", "`docker buildx rm` takes the required builder"),
        ("docker buildx rm other shared", "`docker buildx rm` takes the required builder"),
        ("docker buildx stop --builder shared", "`docker buildx stop` takes the required"),
        ("docker buildx --builder shared stop", "`docker buildx stop` takes the required"),
    ],
)
def test_denied(run, command, why):
    detail = reason(run(command))
    assert why in detail
    assert detail.count("\n  ") == 1
    assert "run on the buildx builder `shared` (`$AGENT_BUILDER_NAME`)" in detail


@pytest.mark.parametrize(
    "command",
    [
        f"docker build {ON} .",
        f"docker build {ON} -t app:1 --load .",
        "docker build --builder=shared .",
        f"docker image build {ON} .",
        f"docker builder build {ON} .",
        f"docker buildx build {ON} --platform linux/arm64 -t other.example/app --push .",
        "docker buildx --builder=shared build .",
        "docker buildx --builder other build --builder shared .",
        f"docker buildx bake {ON} app",
        f"docker compose build {ON}",
        f"docker compose -f prod.yml build {ON} web",
        f"docker-compose build {ON}",
        "BUILDX_BUILDER=shared docker build .",
        "BUILDX_BUILDER=shared DOCKER_BUILDKIT=1 docker build .",
        "BUILDX_BUILDER=other docker build --builder shared .",
        "env BUILDX_BUILDER=shared timeout 600 docker buildx bake",
        "BUILDX_BUILDER=shared docker compose up -d --build",
        "BUILDX_BUILDER=shared docker compose create --build",
        "BUILDX_BUILDER=shared docker-compose up --build",
        'docker build --builder "$AGENT_BUILDER_NAME" .',
        "docker build --builder=${AGENT_BUILDER_NAME} .",
        "BUILDX_BUILDER=$AGENT_BUILDER_NAME docker build .",
        f"DOCKER_BUILDKIT=0 docker buildx build {ON} .",
        f"docker --context other build {ON} .",
        f"DOCKER_HOST=tcp://other.example:2375 docker buildx build {ON} .",
        "docker build --help",
        "docker buildx bake --print",
        "docker compose build --print",
        "docker compose up -d",
        "docker compose up --build=false",
        "docker compose create",
        "docker compose run --rm web build",
        "docker buildx rm other",
        "docker buildx stop --builder other",
        "docker buildx create --name other --driver remote tcp://other.example:1234",
        "docker buildx create --name other --use=false",
        "docker buildx ls",
        "docker buildx inspect shared",
        "docker buildx du --builder shared",
        "docker builder prune -f",
        "docker rm shared",
        "docker stop shared",
        "docker image rm build",
        "docker run --rm img docker build .",
        "docker",
        "docker buildx",
        "echo docker build .",
        "echo 'docker build .' > build.sh",
        "true # docker build .",
        "ssh other.example 'docker build .'",
        "ssh other.example docker build .",
        "cat <<'EOT' > build.sh\ndocker build .\nEOT",
        "git commit -m 'docker build . on the builder'",
    ],
)
def test_allowed(run, command):
    assert run(command) == ""


@pytest.mark.parametrize(
    "command, count",
    [
        (f"docker build {ON} . && docker build .", 1),
        (f"docker build {ON} . ; docker buildx bake", 1),
        ("cd sub && docker build . | tee log", 1),
        ("(cd sub; docker build .)", 1),
        ("if true; then docker build .; fi", 1),
        ("docker build . || docker buildx bake", 2),
        ("docker build .\ndocker build --builder other . 2>&1 | tail", 2),
        (f"docker build {ON} . && docker compose build {ON} | tee log; (docker buildx ls)", 0),
    ],
)
def test_each_command_of_a_list_is_judged(run, command, count):
    out = run(command)
    assert (reason(out).count("\n  ") if out else 0) == count


def test_every_violation_is_listed_once(run):
    command = "docker build --builder other . && docker build --builder other -t a ."
    assert reason(run(command)).count(OTHER) == 1


def test_builder_selected_by_the_session_environment(run, monkeypatch):
    monkeypatch.setenv(build_guard.BUILDER_VAR, "shared")
    assert run("docker build . && docker compose up --build && docker buildx bake") == ""
    assert f"builder `other` {OTHER}" in reason(run("BUILDX_BUILDER=other docker build ."))
    assert f"builder `other` {OTHER}" in reason(run("docker build --builder other ."))
    monkeypatch.setenv(build_guard.BUILDER_VAR, "other")
    assert f"builder `other` {OTHER}" in reason(run("docker build ."))
    assert run("docker build --builder shared .") == ""
    assert run("BUILDX_BUILDER=shared docker build .") == ""


def test_legacy_builder_selected_by_the_session_environment(run, monkeypatch):
    monkeypatch.setenv(build_guard.LEGACY_VAR, "0")
    assert LEGACY in reason(run(f"docker build {ON} ."))
    assert run(f"DOCKER_BUILDKIT=1 docker build {ON} .") == ""


@pytest.mark.parametrize(
    "command",
    [
        "docker build .",
        "docker buildx build --load --builder other .",
        "DOCKER_BUILDKIT=0 docker compose up --build",
        "docker buildx use x",
        "docker buildx create --use",
        "docker buildx rm shared",
    ],
)
@pytest.mark.parametrize("name", [None, "", " "])
def test_inert_without_a_builder(push, monkeypatch, command, name):
    if name is None:
        monkeypatch.delenv(build_guard.NAME_VAR)
    else:
        monkeypatch.setenv(build_guard.NAME_VAR, name)
    assert push(command) == ""


def test_builder_name_comes_from_the_environment(run, monkeypatch):
    monkeypatch.setenv(build_guard.NAME_VAR, "central")
    assert run("docker build --builder central .") == ""
    assert run("docker buildx rm shared") == ""
    detail = reason(run("docker build --builder shared ."))
    assert "builder `shared` is not the required builder `central`" in detail
    assert "`docker buildx build --builder central ...`" in detail


@pytest.mark.parametrize(
    "command, why",
    [
        (f"docker buildx build {ON} --load -t {IMAGE} .", LOCAL),
        (f"docker buildx build {ON} --push --load -t {IMAGE} .", LOCAL),
        (f"docker buildx bake {ON} --load", LOCAL),
        (f"docker build {ON} -o type=docker -t {IMAGE} .", "`--output type=docker` pushes no"),
        (f"docker build {ON} --output=type=docker,dest=i.tar .", "dest=i.tar` pushes no image"),
        (f"docker build {ON} -o type=oci,dest=i.tar .", "dest=i.tar` pushes no image"),
        (f"docker build {ON} -o type=image,name={IMAGE} .", f"name={IMAGE}` pushes no image"),
        (f"docker build {ON} -t {IMAGE} .", UNPUSHED),
        (f"docker image build {ON} -t {IMAGE} .", UNPUSHED),
        (f"docker builder build {ON} -qt {IMAGE} .", UNPUSHED),
        (f"docker buildx build {ON} --push=false -t {IMAGE} .", UNPUSHED),
        (f"docker buildx build {ON} --call build -t {IMAGE} .", UNPUSHED),
        (f"docker buildx bake {ON} app", UNPUSHED),
        (f"docker compose build {ON}", UNPUSHED),
        ("BUILDX_BUILDER=shared docker compose up --build", UNPUSHED),
        (f"docker build {ON} -t app:1 --push .", f"tag `app:1` is not under `{REGISTRY}/`"),
        (f"docker build {ON} --tag=other.example/app --push .", "tag `other.example/app` is not"),
        (f"docker build {ON} -t {IMAGE} -tapp:2 --push .", "tag `app:2` is not"),
        (f"docker build {ON} -t app:1 -o out .", "tag `app:1` is not"),
        (f"docker build {ON} -o type=registry,name=other.example/app .", "`other.example/app`"),
        (
            f"docker build {ON} -o 'type=image,\"name={IMAGE},other.example/app\",push=true' .",
            "tag `other.example/app`",
        ),
        (f"docker buildx bake {ON} --push --set app.tags=app:1", "tag `app:1` is not"),
        (f"docker buildx bake {ON} --set *.output=type=docker", "`--output type=docker` pushes"),
    ],
)
def test_registry_requires_a_pushed_result_under_it(push, monkeypatch, command, why):
    detail = reason(push(command))
    assert why in detail
    assert detail.count("\n  ") == 1
    assert f"`-t {REGISTRY}/<name>:<tag> --push`" in detail
    assert "`$AGENT_BUILD_REGISTRY`" in detail
    monkeypatch.delenv(build_guard.REGISTRY_VAR)
    assert push(command) == ""


@pytest.mark.parametrize(
    "command",
    [
        f"docker build {PUSH}",
        f"docker buildx build --platform linux/arm64 {PUSH}",
        f"BUILDX_BUILDER=shared docker build -f Dockerfile --build-arg A=b -t {IMAGE} --push .",
        f"docker build {ON} -t $AGENT_BUILD_REGISTRY/app:1 --push .",
        f"docker build {ON} -t ${{AGENT_BUILD_REGISTRY}}/app:1 --push .",
        f"docker build {ON} -o type=registry -t {IMAGE} .",
        f"docker build {ON} --output type=registry,registry.insecure=true -t {IMAGE} .",
        f"docker build {ON} --output type=image,name={IMAGE},push=true .",
        f"docker build {ON} -o type=local,dest=out .",
        f"docker build {ON} --output=type=tar,dest=out.tar .",
        f"docker build {ON} -o type=cacheonly .",
        f"docker build {ON} -o out .",
        f"docker build {ON} -o - .",
        f"docker build {ON} -o $OUT .",
        f"docker build {ON} -t $REG/app --push .",
        f"docker build {ON} --check .",
        f"docker build {ON} --call=check .",
        f"docker build {ON} --call outline .",
        "docker build --help",
        "docker buildx bake --print",
        f"docker buildx bake {ON} --push",
        f"docker buildx bake {ON} --set *.output=type=registry",
        f"docker buildx bake {ON} --push -- --load",
        f"docker compose build {ON} --push",
        f"docker compose -f prod.yml build {ON} --push web",
        "BUILDX_BUILDER=shared docker-compose build --push",
        "docker compose up -d",
    ],
)
def test_registry_allows(push, command):
    assert push(command) == ""


def test_registry_and_builder_reasons_are_listed_together(push):
    detail = reason(push("docker build --load -t app:1 ."))
    assert detail.count("\n  ") == 3
    assert NONE in detail and LOCAL in detail and "tag `app:1`" in detail


def test_registry_is_read_without_its_trailing_slash(push, monkeypatch):
    monkeypatch.setenv(build_guard.REGISTRY_VAR, f" {REGISTRY}/ ")
    assert push(f"docker build {PUSH}") == ""
    assert f"under `{REGISTRY}/`" in reason(push(f"docker build {ON} -t app:1 --push ."))


def test_non_bash_and_bad_payloads_pass(run, monkeypatch, capsys):
    assert run("true") == ""
    payload = {"tool_name": "Write", "tool_input": {"content": "docker build ."}}
    assert hooktest.drive(build_guard.main, payload, monkeypatch, capsys) == ""
    assert hooktest.drive(build_guard.main, None, monkeypatch, capsys) == ""
