"""Static PyPI declarations from one supplied Git blob, without following includes."""

import json
from pathlib import Path
import re
import tomllib

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

import ci_versions
import commits

INPUTS = (
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    ".github/workflows/*.yml",
    ".github/workflows/*.yaml",
    "Dockerfile",
    "Dockerfile.*",
    "*.Dockerfile",
    *(
        f"{stem}{suffix}"
        for stem in ("requirements", "constraints")
        for suffix in ("*.txt", "*.in", "/*.txt", "/*.in", ".lock")
    ),
)
INDEX = re.compile(
    r"^(?:--(?:no-index|(?:extra-|default-)?index(?:-url)?|find-links)(?:=|$)|-[if])"
)
ENV = re.compile(r"\b(?:PIP|UV)_(?:(?:EXTRA_|DEFAULT_)?INDEX(?:_URL)?|NO_INDEX|FIND_LINKS)\b")


def _parse(items, omitted=()):
    for item in items:
        if not isinstance(item, str) or "$" in item:
            continue
        try:
            req = Requirement(item)
        except InvalidRequirement:
            continue
        if (
            not req.url
            and canonicalize_name(req.name) not in omitted
            and not req.name.lower().endswith((".whl", ".tar.gz", ".tar.bz2", ".tar.xz", ".zip"))
        ):
            yield req


def _project(doc):
    project = doc.get("project", {})
    uv = doc.get("tool", {}).get("uv", {})
    if any(k in uv for k in ("index-url", "extra-index-url", "no-index", "find-links")) or any(
        index.get("default") for index in uv.get("index", [])
    ):
        return
    omitted = {canonicalize_name(name) for name in uv.get("sources", {})}
    omitted.add(canonicalize_name(project.get("name", "")))
    for deps in (
        project.get("dependencies", []),
        doc.get("build-system", {}).get("requires", []),
        *project.get("optional-dependencies", {}).values(),
        *doc.get("dependency-groups", {}).values(),
    ):
        if isinstance(deps, list):
            yield from _parse(deps, omitted)


def _locked(doc, poetry):
    for package in doc.get("package", []):
        source = package.get("source", {})
        registry = source.get("url" if poetry else "registry", "")
        if registry.rstrip("/") == "https://pypi.org/simple" or (poetry and not source):
            yield Requirement(f"{package['name']}=={package['version']}")


def _lines(text):
    lines = [line.strip() for line in text.replace("\\\n", "").splitlines()]
    if any(INDEX.match(line.split(maxsplit=1)[0]) for line in lines if line):
        return
    yield from _parse(re.split(r"\s+(?:#|--hash[= ])", line, 1)[0] for line in lines)


def _install(argv):
    if not argv:
        return
    name, args = ci_versions.program(argv)
    if name == "uv" and args[:1] == ["pip"]:
        args = args[1:]
    elif not ci_versions.PIP.fullmatch(name):
        return
    if any(INDEX.match(arg) for arg in args):
        return
    installing = False
    tokens = iter(args)
    for token in tokens:
        if token in ci_versions.PIP_FILE_OPTS or token in ci_versions.PIP_VALUE_OPTS:
            next(tokens, None)
        elif not token.startswith("-"):
            if installing:
                yield token
            elif token == "install":
                installing = True
            else:
                return


def _shell(script):
    if not isinstance(script, str) or ENV.search(script):
        return
    script = re.sub(r"\$\{\{.*?\}\}", "$DYNAMIC", script, flags=re.S)
    for segment in commits.segments(script):
        yield from _parse(_install(commits.unwrap(segment).argv))


def _workflow(doc):
    if ENV.search(str(doc.get("env", {}))):
        return
    for job in doc.get("jobs", {}).values():
        if ENV.search(str(job.get("env", {}))):
            continue
        for step in job.get("steps", []):
            if not ENV.search(str(step.get("env", {}))):
                yield from _shell(step.get("run"))


def docker_runs(text, public_only=False):
    for line in text.replace("\\\n", "").splitlines():
        if public_only and re.match(r"(?i)^\s*(?:ENV|ARG)\s", line) and ENV.search(line):
            return
        match = re.match(r"(?i)^\s*RUN\s+(?:--\S+\s+)*(.*)", line)
        if match:
            yield json.loads(match[1]) if match[1].startswith("[") else match[1]


def _docker(text):
    for run in docker_runs(text, public_only=True):
        if isinstance(run, list):
            yield from _parse(_install(run))
        else:
            yield from _shell(run)


def requirements(path: Path, text: str) -> set[Requirement]:
    """Extract declarations that can be checked against public PyPI."""
    try:
        if path.name in ("uv.lock", "poetry.lock"):
            return set(_locked(tomllib.loads(text), path.name == "poetry.lock"))
        if path.name == "pyproject.toml":
            return set(_project(tomllib.loads(text)))
        if path.suffix in (".yml", ".yaml"):
            return set(_workflow(yaml.safe_load(text)))
        if "Dockerfile" in path.name:
            return set(_docker(text))
        return set(_lines(text))
    except (ValueError, AttributeError, TypeError, yaml.YAMLError):
        return set()
