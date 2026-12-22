"""The black and pylint versions a repo's CI runs over a path, read from its GitHub
workflows and resolved against PyPI, Launchpad or a pin, compared with the local
tool, so a check that passes locally passes in CI."""

import functools
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from collections import namedtuple

import commits

try:
    import yaml
    from packaging.requirements import InvalidRequirement, Requirement as PipRequirement
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version
except ImportError as error:  # pragma: no cover
    MISSING = error.name
else:
    MISSING = None

TOOLS = ("black", "pylint")
WORKFLOWS = (".github", "workflows")
PRE_COMMIT_CONFIG = ".pre-commit-config.yaml"
PRE_COMMIT_REPOS = {
    "https://github.com/psf/black": "black",
    "https://github.com/psf/black-pre-commit-mirror": "black",
    "https://github.com/pylint-dev/pylint": "pylint",
    "https://github.com/pycqa/pylint": "pylint",
}
PYTHON = re.compile(r"python[0-9.]*")
PIP = re.compile(r"pip[0-9.]*")
RUNNER = re.compile(r"ubuntu-(latest|\d+\.\d+)(-arm)?")
VERSION_TEXT = re.compile(r"\d+(?:\.\d+)+[0-9A-Za-z.+]*")
PIP_FILE_OPTS = {"-r": False, "--requirement": False, "-c": True, "--constraint": True}
PIP_VALUE_OPTS = frozenset(
    "-e --editable --group -i --index-url --extra-index-url -f --find-links -t --target "
    "--prefix --root --python -p --platform --python-version --implementation --abi "
    "--upgrade-strategy --src --cache-dir --log --proxy --retries --timeout --trusted-host "
    "--cert --client-cert --exists-action --no-binary --only-binary --report -C "
    "--config-settings --progress-bar --index --default-index --with --suffix".split()
)

PYPI = "https://pypi.org/pypi/{}/json"
LAUNCHPAD = "https://api.launchpad.net/1.0/ubuntu"
RUNNER_README = "https://raw.githubusercontent.com/actions/runner-images/main/README.md"
USER_AGENT = "agent-guards"
TIMEOUT = 10
MAX_AGE = 86400

Install = namedtuple("Install", "tool manager spec runner source")
Use = namedtuple("Use", "tool directory install")
Requirement = namedtuple("Requirement", "tool version source")
Mismatch = namedtuple("Mismatch", "complaint fix")


def _version(text):
    try:
        return Version(text)
    except InvalidVersion:
        return None


def upstream(debian):
    """Return the upstream part of a Debian version as a Version, else None."""
    text = re.sub(r"^\d+:", "", debian)
    text = text.rpartition("-")[0] or text
    return _version(re.split(r"\+", text.replace("~", ""))[0])


def relative(path):
    """Return a repo-relative posix path, '' for the root."""
    path = posixpath.normpath(path)
    return "" if path == "." else path


def cache_file():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "agent-guards", "ci_versions.json")


def download(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.read().decode("utf-8")


def _load_cache():
    try:
        with open(cache_file(), encoding="utf-8") as handle:
            cache = json.load(handle)
    except (OSError, ValueError):
        return {}
    return cache if isinstance(cache, dict) else {}


def _store_cache(cache):
    folder = os.path.dirname(cache_file())
    try:
        os.makedirs(folder, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=folder, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cache, handle)
        os.replace(temp, cache_file())
    except OSError:
        pass


@functools.cache
def lookup(url, extract):
    """Return extract(body of url), from a cache entry under a day old, else fetched and
    cached, else from a stale entry; None when none of those is available."""
    cache = _load_cache()
    entry = cache.get(url)
    entry = entry if isinstance(entry, dict) and "value" in entry else None
    if entry and time.time() - entry.get("at", 0) < MAX_AGE:
        return entry["value"]
    try:
        value = extract(download(url))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return entry["value"] if entry else None
    cache[url] = {"at": time.time(), "value": value}
    _store_cache(cache)
    return value


def pypi_releases(text):
    """Return the release versions on a PyPI JSON page with at least one unyanked file."""
    releases = json.loads(text)["releases"]
    return [v for v, files in releases.items() if files and not all(f["yanked"] for f in files)]


def launchpad_versions(text):
    return [entry["source_package_version"] for entry in json.loads(text)["entries"]]


def series_names(text):
    return {entry["version"]: entry["name"] for entry in json.loads(text)["entries"]}


def ubuntu_latest(text):
    """Return the Ubuntu release of the runner-images README row labelled ubuntu-latest."""
    for line in text.splitlines():
        found = re.search(r"Ubuntu (\d+\.\d+)", line)
        if line.startswith("|") and "`ubuntu-latest`" in line and found:
            return found[1]
    raise ValueError("no ubuntu-latest row")


def series(runner):
    """Return the Ubuntu series name (noble, ...) a runs-on label boots, else None."""
    release = RUNNER.fullmatch(runner)[1]
    if release == "latest":
        release = lookup(RUNNER_README, ubuntu_latest)
    return (lookup(f"{LAUNCHPAD}/series", series_names) or {}).get(release)


@functools.cache
def ci_version(install):
    """Return the Version an Install puts on the runner, None when it cannot be resolved."""
    if install.manager == "pin":
        return _version(install.spec)
    if install.manager == "pip":
        spec = SpecifierSet(install.spec)
        exact = [s.version for s in spec if s.operator in ("==", "===") and "*" not in s.version]
        if exact:
            return _version(exact[0])
        releases = lookup(PYPI.format(install.tool), pypi_releases)
        versions = [v for v in map(_version, releases or []) if v is not None]
        return max(spec.filter(versions), default=None)
    name = series(install.runner)
    if name is None:
        return None
    query = urllib.parse.urlencode(
        {
            "ws.op": "getPublishedSources",
            "source_name": install.tool,
            "exact_match": "true",
            "distro_series": f"{LAUNCHPAD}/{name}",
            "status": "Published",
        }
    )
    sources = lookup(f"{LAUNCHPAD}/+archive/primary?{query}", launchpad_versions)
    return max((v for v in map(upstream, sources or []) if v is not None), default=None)


def program(argv):
    """Return (name, args): the module run by `python -m NAME args`, else argv0's basename."""
    name = os.path.basename(argv[0])
    if PYTHON.fullmatch(name) and "-m" in argv[1:-1]:
        i = argv.index("-m", 1)
        if all(token.startswith("-") for token in argv[1:i]):
            return argv[i + 1], argv[i + 2 :]
    return name, argv[1:]


def _subcommand(args):
    """Return (first operand, the arguments after it), past leading options."""
    for i, token in enumerate(args):
        if not token.startswith("-"):
            return token, args[i + 1 :]
    return None, []


def _toml(path):
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _requirement(text):
    try:
        return PipRequirement(text)
    except InvalidRequirement:
        return None


def _project(path, extras):
    """Yield the dependencies of the project at path with the named extras."""
    project = _toml(os.path.join(path, "pyproject.toml")).get("project", {})
    optional = project.get("optional-dependencies", {})
    name = canonicalize_name(project.get("name", ""))
    pending, seen = list(project.get("dependencies", [])), set()
    pending += [dep for extra in extras for dep in optional.get(extra, [])]
    while pending:
        dep = pending.pop()
        req = _requirement(dep)
        if req is not None and canonicalize_name(req.name) == name:
            for extra in req.extras - seen:
                seen.add(extra)
                pending += optional.get(extra, [])
        else:
            yield dep


def _group(path, name):
    """Yield the requirements of a pyproject dependency group, following include-group."""
    groups = _toml(os.path.join(path, "pyproject.toml")).get("dependency-groups", {})
    pending, seen = [name], set()
    while pending:
        name = pending.pop()
        seen.add(name)
        for item in groups.get(name, []):
            if isinstance(item, str):
                yield item
            elif isinstance(item, dict) and item.get("include-group") not in seen:
                pending.append(item.get("include-group"))


def _operand(value, cwd):
    """Yield the requirements a pip install operand names: a local project or itself."""
    found = re.fullmatch(r"([^\[]+)(?:\[([^\]]*)\])?", value)
    path = found[1] if found else value
    if ("/" in path or path.startswith(".")) and os.path.isdir(commits.resolve(cwd, path)):
        extras = [e.strip() for e in (found[2] or "").split(",") if e.strip()]
        yield from _project(commits.resolve(cwd, path), extras)
    else:
        yield value


def _requirements_file(path, constraint, seen, operand):
    """Yield (constraint, requirement) for each line of a requirements file."""
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return
    for line in text.replace("\\\n", "").splitlines():
        line = re.sub(r"(^|\s)#.*", "", line).strip()
        if line.startswith("-"):
            for nested, req in pip_items(shlex.split(line), os.path.dirname(path), seen, operand):
                yield nested or constraint, req
        elif line:
            yield constraint, line


def pip_items(args, cwd, seen=frozenset(), operand=_operand):
    """Yield (constraint, requirement string) for `pip install` arguments run in cwd,
    following requirement and constraint files, local projects and dependency groups."""
    i = 0
    while i < len(args):
        token, i = args[i], i + 1
        opt, eq, value = token.partition("=")
        if token[:2] in ("-r", "-c", "-e") and len(token) > 2 and token[2] != "=":
            opt, eq, value = token[:2], "=", token[2:]
        if opt in PIP_FILE_OPTS or opt in PIP_VALUE_OPTS:
            if not eq:
                value, i = (args[i] if i < len(args) else ""), i + 1
        elif token.startswith("-"):
            continue
        else:
            opt, value = None, token
        if cwd is None and (opt in PIP_FILE_OPTS or opt == "--group"):
            continue
        if opt in PIP_FILE_OPTS:
            path = commits.resolve(cwd, value)
            if path not in seen:
                yield from _requirements_file(path, PIP_FILE_OPTS[opt], seen | {path}, operand)
        elif opt == "--group":
            where, _, name = value.rpartition(":")
            yield from ((False, req) for req in _group(commits.resolve(cwd, where), name))
        elif opt in (None, "-e", "--editable"):
            yield from ((False, req) for req in operand(value, cwd))


def pip_requirements(args, cwd):
    """Return {tool: SpecifierSet} for each tool `pip install args` installs."""
    specs, wanted = {}, set()
    for constraint, text in pip_items(args, cwd):
        req = _requirement(text)
        name = req and canonicalize_name(req.name)
        if name in TOOLS:
            specs[name] = specs.get(name, SpecifierSet()) & req.specifier
            wanted |= set() if constraint else {name}
    return {name: specs[name] for name in wanted}


def installs(argv, cwd, runner=None, source=""):
    """Return {tool: Install or None} for the tools a simple command installs, None
    where the install is not one modelled (apt off an Ubuntu runner)."""
    name, args = program(argv)
    sub, rest = _subcommand(args)
    if name == "uv" and sub in ("pip", "tool"):
        sub, rest = _subcommand(rest)
    if sub != "install":
        return {}
    if PIP.fullmatch(name) or name in ("uv", "pipx"):
        found = pip_requirements(rest, cwd)
        return {tool: Install(tool, "pip", str(spec), None, source) for tool, spec in found.items()}
    if name not in ("apt-get", "apt"):
        return {}
    found = {}
    for token in rest:
        tool, _, pin = token.partition("=")
        if tool not in TOOLS:
            continue
        if pin:
            found[tool] = Install(tool, "pin", str(upstream(pin) or pin), None, source)
        else:
            found[tool] = runner and Install(tool, "apt", "", runner, source)
    return found


def runs(argv):
    """Return the tool a simple command runs -- black, pylint or pre-commit -- else None."""
    name, args = program(argv)
    if name in TOOLS:
        return name
    return "pre-commit" if name == "pre-commit" and _subcommand(args)[0] == "run" else None


def _pre_commit(root, where):
    try:
        with open(os.path.join(root, PRE_COMMIT_CONFIG), encoding="utf-8") as handle:
            config = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError):
        return []
    found = []
    for repo in (config or {}).get("repos") or []:
        url = str(repo.get("repo", "")).lower().removesuffix(".git").rstrip("/")
        tool, rev = PRE_COMMIT_REPOS.get(url), str(repo.get("rev", ""))
        if tool:
            source = f"{where}: pre-commit {url}@{rev}"
            found.append(Use(tool, "", Install(tool, "pin", rev.removeprefix("v"), None, source)))
    return found


def _action(root, where, step):
    """Return the Uses of a step running the psf/black or pre-commit action."""
    action, _, ref = str(step.get("uses", "")).partition("@")
    options = step.get("with") or {}
    if action.lower() == "pre-commit/action":
        return _pre_commit(root, where)
    if action.lower() != "psf/black":
        return []
    source, wanted = f"{where}: uses {action}@{ref}", str(options.get("version") or "")
    if wanted:
        try:
            install = Install("black", "pip", str(SpecifierSet(wanted)), None, source)
        except InvalidSpecifier:
            install = Install("black", "pip", f"=={wanted}", None, source)
    elif _version(ref.removeprefix("v")):
        install = Install("black", "pin", ref.removeprefix("v"), None, source)
    else:
        install = Install("black", "pip", "", None, source) if ref == "stable" else None
    src = shlex.split(str(options.get("src") or "."))
    return [Use("black", relative(path), install) for path in src]


def _working_directory(node, default):
    path = ((node.get("defaults") or {}).get("run") or {}).get("working-directory")
    return relative(path) if isinstance(path, str) else default


def _job(root, where, job, base):
    """Return the Uses of the tools in one workflow job, each with the install before it."""
    labels = job.get("runs-on")
    labels = [labels] if isinstance(labels, str) else labels if isinstance(labels, list) else []
    runner = next((x for x in labels if isinstance(x, str) and RUNNER.fullmatch(x)), None)
    latest, found = {}, []
    for step in job.get("steps") or []:
        if not isinstance(step, dict):
            continue
        directory = step.get("working-directory")
        directory = relative(directory) if isinstance(directory, str) else base
        found += _action(root, where, step)
        for segment in commits.segments(str(step.get("run") or "")):
            argv = commits.unwrap(segment).argv
            if not argv:
                continue
            source = f"{where}: {' '.join(argv)}"
            latest.update(installs(argv, os.path.join(root, directory), runner, source))
            tool = runs(argv)
            if tool == "pre-commit":
                found += _pre_commit(root, where)
            elif tool:
                found.append(Use(tool, directory, latest.get(tool)))
    return found


def workflows(root):
    """Return the repo-relative paths of root's GitHub workflow files."""
    try:
        names = sorted(os.listdir(os.path.join(root, *WORKFLOWS)))
    except OSError:
        return []
    return ["/".join((*WORKFLOWS, n)) for n in names if n.endswith((".yml", ".yaml"))]


def workflow_jobs(path, workflow):
    """Yield job names, settings and inherited run directories."""
    if isinstance(workflow, dict):
        base = _working_directory(workflow, "")
        for name, job in (workflow.get("jobs") or {}).items():
            if isinstance(job, dict):
                yield f"{path} job {name}", job, _working_directory(job, base)


@functools.cache
def uses(root):
    """Return every Use of black or pylint in root's CI workflows."""
    found = []
    for path in workflows(root):
        try:
            with open(os.path.join(root, path), encoding="utf-8") as handle:
                workflow = yaml.safe_load(handle)
        except (OSError, yaml.YAMLError):
            continue
        for where, job, base in workflow_jobs(path, workflow):
            found += _job(root, where, job, base)
    return tuple(found)


def _covers(directory, path):
    return directory in ("", path) or path.startswith(directory + "/")


def required(root, path, tool):
    """Return the Requirements of tool over the repo-relative path: one per distinct version
    among the deepest CI steps running it there, () when CI does not run it there or
    installs it in a way not modelled. A version is None when it cannot be resolved."""
    path = relative(path)
    covering = [use for use in uses(root) if use.tool == tool and _covers(use.directory, path)]
    if not covering:
        return ()
    depth = max(len(use.directory) for use in covering)
    found = {}
    for use in covering:
        if len(use.directory) == depth and use.install:
            version = ci_version(use.install)
            found.setdefault(version, Requirement(tool, version, use.install.source))
    return tuple(found.values())


def directories(root, tool):
    """Return the repo-relative directories CI runs tool over."""
    return sorted({use.directory for use in uses(root) if use.tool == tool})


@functools.cache
def installed(command=("black",)):
    """Return the Version `command --version` reports, None when it does not run."""
    try:
        proc = subprocess.run(
            [*command, "--version"], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    found = VERSION_TEXT.search(proc.stdout.partition("\n")[0]) if proc.returncode == 0 else None
    return _version(found[0]) if found else None


def mismatch(root, path, tool, command=None):
    """Return a Mismatch(complaint, fix) when the local tool (run as command) is not the
    version CI runs over the repo-relative path, else None."""
    if MISSING and workflows(root):
        return Mismatch(
            f"reading CI's {tool} version needs the Python module {MISSING}",
            "apt-get install python3-yaml python3-packaging",
        )
    found = required(root, path, tool)
    if not found:
        return None
    where = "; ".join(req.source for req in found)
    if any(req.version is None for req in found):
        return Mismatch(
            f"the {tool} version CI uses ({where}) could not be resolved from PyPI or "
            "Launchpad, so the local version cannot be checked",
            "retry with network access to pypi.org and api.launchpad.net",
        )
    if len(found) > 1:
        versions = ", ".join(f"{req.version} ({req.source})" for req in found)
        return Mismatch(
            f"CI runs {tool} over {path or '.'} at more than one version: {versions}",
            f"make CI run one {tool} version over {path or '.'}",
        )
    want, have = found[0], installed(command or (tool,))
    if have == want.version:
        return None
    local = f"{tool} {have} is installed" if have else f"{tool} is not installed"
    return Mismatch(
        f"{local} but CI ({want.source}) uses {tool} {want.version}",
        f"pip install {tool}=={want.version}",
    )


def main(argv=None):
    """Print CI's version of each tool per directory it covers, for the repo at argv[0]."""
    argv = sys.argv[1:] if argv is None else argv
    root = commits.toplevel(argv[0] if argv else os.getcwd()) or os.getcwd()
    for tool in TOOLS:
        for directory in directories(root, tool):
            for req in required(root, directory, tool):
                print(f"{tool} {directory or '.'}: {req.version} ({req.source})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
