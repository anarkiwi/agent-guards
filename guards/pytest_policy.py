"""Check pytest distribution in GitHub Actions at the outgoing commit."""

import configparser
import functools
import posixpath
import re
import shlex
import tomllib

import yaml

import ci_versions
import commits
import docker_mount_guard
import wait_guard
from ref_transaction import git

CONFIGS = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)
INFO = {"-h", "--help", "-V", "--version", "--collect-only", "--co"}


def options(path, text):
    if path.endswith(".toml"):
        doc = tomllib.loads(text)
        table = doc.get("tool", {}).get("pytest") if path == "pyproject.toml" else doc.get("pytest")
        if table is None:
            return None
        value = table.get("ini_options", table).get("addopts", "")
        return value if isinstance(value, list) else shlex.split(value)
    parser = configparser.RawConfigParser()
    parser.read_string(text)
    section = "tool:pytest" if path == "setup.cfg" else "pytest"
    if path.endswith(".ini") or parser.has_section(section):
        return shlex.split(parser.get(section, "addopts", fallback=""))
    return None


@functools.lru_cache(maxsize=128)
def defaults(tip, directory, config):
    while True:
        paths = [
            posixpath.normpath(posixpath.join(directory, name))
            for name in ([config] if config else CONFIGS)
        ]
        present = set(git("ls-tree", "-z", "--name-only", tip, "--", *paths).decode().split("\0"))
        for path in paths:
            if path in present:
                opts = options(
                    posixpath.basename(path), git("cat-file", "blob", f"{tip}:{path}").decode()
                )
                if opts is not None:
                    return opts
        if config or directory in ("", ".", "/"):
            return []
        directory = posixpath.dirname(directory)


def argument(args, *names):
    for i in reversed(range(len(args))):
        key, sep, value = args[i].partition("=")
        if key in names:
            return value if sep else next(iter(args[i + 1 :]), "")
        if "-n" in names and key.startswith("-n") and len(key) > 2:
            return key[2:]
    return None


def compliant(tip, directory, args, env):
    args = shlex.split(env) + args
    if "--" in args:
        args = args[: args.index("--")]
    if INFO.intersection(args):
        return True
    config = argument(args, "-c", "--config-file")
    override = argument(args, "-o", "--override-ini") or ""
    opts = (
        shlex.split(override[8:])
        if override.startswith("addopts=")
        else defaults(tip, directory, config)
    )
    args = opts + args
    workers = argument(args, "-n", "--numprocesses")
    if workers == "0" or "no:xdist" in args or "-pno:xdist" in args:
        return True
    return bool(workers and argument(args, "--dist") == "worksteal")


def runner(argv):
    docker = docker_mount_guard.run_args(argv)
    if docker is not None:
        argv = docker_mount_guard.container_args(docker)[1]
    if argv[:2] in (["uv", "run"], ["poetry", "run"]):
        args = argv[2:]
        argv = args[
            wait_guard.skip_options(
                args, {"--group", "--with", "--python", "--extra", "--project"}
            ) :
        ]
    return ci_versions.program(argv) if argv else ("", [])


def invocations(step, base, env):
    directory = step.get("working-directory", base)
    script = re.sub(r"\$\{\{.*?\}\}", "DYNAMIC", str(step.get("run", "")), flags=re.S)
    for segment in commits.segments(script):
        run = commits.unwrap(segment)
        argv = run.argv
        if argv[:1] == ["cd"] and len(argv) == 2:
            directory = posixpath.normpath(posixpath.join(directory, argv[1]))
            continue
        name, args = runner(argv)
        if name in ("pytest", "py.test"):
            assignments = dict(item.split("=", 1) for item in run.assignments)
            yield directory, args, assignments.get("PYTEST_ADDOPTS", env)


def failures(tip, path, workflow):
    for where, job, base in ci_versions.workflow_jobs(path, workflow):
        for index, step in enumerate(job.get("steps") or [], 1):
            if not isinstance(step, dict):
                continue
            env = ""
            for values in (workflow.get("env"), job.get("env"), step.get("env")):
                if isinstance(values, dict):
                    env = str(values.get("PYTEST_ADDOPTS", env))
            for directory, args, extra in invocations(step, base, env):
                if not compliant(tip, directory, args, extra):
                    yield f"{where} step {index}"


def verify(tip):
    paths = (
        git("ls-tree", "-z", "--name-only", tip, "--", ".github/workflows/").decode().split("\0")
    )
    errors = []
    for path in paths:
        if path.endswith((".yml", ".yaml")):
            raw = git("cat-file", "blob", f"{tip}:{path}")
            if b"pytest" in raw or b"py.test" in raw:
                try:
                    errors.extend(failures(tip, path, yaml.safe_load(raw)))
                except (yaml.YAMLError, configparser.Error) as exc:
                    raise ValueError(f"{path}: {exc}") from exc
    if errors:
        raise ValueError(
            ", ".join(errors)
            + ": install pytest-xdist and use pytest -n auto --dist=worksteal in CI or set addopts"
        )
