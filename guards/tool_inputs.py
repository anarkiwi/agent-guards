"""Extract tool identities from Python, installation commands and dependency files."""

import ast
import os
from pathlib import Path
import re
import tomllib

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename

import ci_versions
import commits
import docker_mount_guard
import pypi_inputs
import wait_guard


def package(text):
    filename = text.split("#", 1)[0].split("?", 1)[0].rsplit("/", 1)[-1]
    try:
        if filename.endswith(".whl"):
            return parse_wheel_filename(filename)[0]
        if filename.endswith((".tar.gz", ".zip")):
            return parse_sdist_filename(filename)[0]
        return canonicalize_name(Requirement(text).name)
    except (InvalidRequirement, ValueError):
        match = re.search(r"[#&]egg=([\w.-]+)", text)
        return canonicalize_name(match[1]) if match else None


def imports(source):
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module
        elif isinstance(node, ast.Call) and node.args:
            arg = node.args[0]
            if (
                isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and ast.unparse(node.func)
                in ("__import__", "importlib.import_module", "pytest.importorskip")
            ):
                yield arg.value


def project(doc, extras=None):
    metadata = doc.get("project", {})
    yield from (("packages", item) for item in metadata.get("dependencies", []))
    yield from (("packages", item) for item in doc.get("build-system", {}).get("requires", []))
    for name, deps in metadata.get("optional-dependencies", {}).items():
        if extras is None or name in extras:
            yield from (("dev" if name == "dev" else "packages", item) for item in deps)
    if extras is None:
        for group in doc.get("dependency-groups", {}).values():
            yield from (("packages", item) for item in group if isinstance(item, str))
        poetry = doc.get("tool", {}).get("poetry", {})
        for section in [poetry, *poetry.get("group", {}).values()]:
            yield from (("packages", name) for name in section.get("dependencies", {}))


def operand(value, cwd):
    path, _, extra = value.partition("[")
    if cwd and (path.startswith(".") or "/" in path):
        root = Path(cwd, path)
        config = root / "pyproject.toml"
        if config.is_file():
            for kind, dep in project(
                tomllib.loads(config.read_text(encoding="utf-8")), extra.rstrip("]").split(",")
            ):
                yield kind, dep, root
            return
    yield "packages", value, None


def installs(args, cwd):
    for constraint, item in ci_versions.pip_items(args, cwd, operand=operand):
        if not constraint:
            kind, dep, root = item if isinstance(item, tuple) else ("packages", item, None)
            yield kind, package(dep), root


def python_source(args, cwd):
    i = wait_guard.skip_options(args, {"-W", "-X"})
    if "-c" in args[:i] and i < len(args):
        yield from (("modules", mod.partition(".")[0], None) for mod in imports(args[i]))
    elif cwd and i < len(args) and args[i].endswith(".py"):
        path = Path(cwd, args[i])
        if path.is_file():
            yield from (
                ("modules", mod.partition(".")[0], path) for mod in imports(path.read_bytes())
            )


def command(argv, cwd=None):
    if not argv:
        return
    docker = docker_mount_guard.run_args(argv)
    if docker is not None:
        yield from command(docker_mount_guard.container_args(docker)[1])
        return
    name, args = ci_versions.program(argv)
    yield "commands", name, None
    if name != os.path.basename(argv[0]):
        yield "modules", name.partition(".")[0], None
    if ci_versions.PYTHON.fullmatch(name):
        yield from python_source(args, cwd)
    elif name in ("bash", "sh") and args[:1] in (["-c"], ["-lc"]) and len(args) > 1:
        yield from shell(args[1], cwd)
    elif name == "agent-wait" and args[:1] == ["cmd"] and "--" in args:
        yield from command(args[args.index("--") + 1 :], cwd)
    elif name in ("apt", "apt-get") and "install" in args:
        yield from (
            ("apt", item.split("=")[0].split(":")[0], None)
            for item in args[args.index("install") + 1 :]
        )
    elif ci_versions.PIP.fullmatch(name) or name in ("uv", "uvx", "pipx", "poetry", "pdm"):
        yield from python_tools(name, args, cwd)


def python_tools(name, args, cwd):
    tool = name in ("uvx", "pipx") or args[:1] == ["tool"]
    if args[:2] == ["pip", "sync"]:
        for path in args[2:]:
            if not path.startswith("-"):
                yield from installs(["-r", path], cwd)
        return
    if name == "uvx":
        args = ["run", *args]
    if name == "uv" and args[:1] in (["pip"], ["tool"]):
        args = args[1:]
    if args[:1] == ["run"]:
        yield from run_args(args[1:], tool, cwd)
    elif args[:1] == ["sync"] and cwd:
        for filename in ("pyproject.toml", "uv.lock"):
            path = Path(cwd, filename)
            if path.is_file():
                yield from declarations(path, path.read_text(encoding="utf-8"))
    else:
        i = wait_guard.skip_options(args, ci_versions.PIP_VALUE_OPTS)
        if i < len(args) and args[i] in ("install", "add", "inject"):
            yield from installs(args[i + 1 :], cwd)


def run_args(args, tool, cwd):
    i = wait_guard.skip_options(args, {"--with", "--from", "--python", "--group", "--extra"})
    for j, token in enumerate(args[:i]):
        key, sep, value = token.partition("=")
        if key in ("--with", "--from"):
            yield from installs([value] if sep else args[j + 1 : j + 2], cwd)
    if tool and i < len(args):
        yield "packages", package(args[i]), None
    yield from command(args[i:], cwd)


def heredocs(script):
    bodies = []
    if "<<" in script:
        commits.drop_heredocs(script, bodies)
    for header, body in bodies:
        for segment in commits.segments(header):
            argv = commits.unwrap(segment).argv
            if "<<" in argv and ci_versions.PYTHON.fullmatch(os.path.basename(argv[0])):
                yield from (("modules", mod.partition(".")[0], None) for mod in imports(body))


def shell(script, cwd=None):
    yield from heredocs(script)
    for segment in commits.segments(script):
        yield from command(commits.unwrap(segment).argv, cwd)


def declarations(path, text):
    if path.suffix == ".py":
        yield from (("modules", mod.partition(".")[0], None) for mod in imports(text))
    elif path.name == "pyproject.toml":
        for kind, dep in project(tomllib.loads(text)):
            yield kind, package(dep), path.parent if kind == "dev" else dep
    elif path.name in ("uv.lock", "poetry.lock"):
        for entry in tomllib.loads(text).get("package", []):
            yield "packages", canonicalize_name(entry["name"]), entry.get("version")
    elif path.suffix in (".yaml", ".yml"):
        for _, job, _ in ci_versions.workflow_jobs(path, yaml.safe_load(text)):
            for step in job.get("steps") or []:
                if isinstance(step, dict):
                    yield from shell(str(step.get("run", "")))
    elif "Dockerfile" in path.name:
        yield from docker_commands(text)
    else:
        for line in text.replace("\\\n", "").splitlines():
            item = re.split(r"\s+(?:#|--hash[= ])", line.strip(), 1)[0]
            yield "packages", package(item), item


def docker_commands(text):
    for run in pypi_inputs.docker_runs(text):
        if isinstance(run, list):
            yield from command(run)
        else:
            yield from shell(run)
