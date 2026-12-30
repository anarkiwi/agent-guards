"""Select runtime precision audits from the outgoing Git objects."""

from pathlib import PurePosixPath
import subprocess
import sys
import tomllib

from packaging.version import Version

from ref_transaction import FILE_MODES, git

PROJECT = "pyproject.toml"
MINIMUM = Version("0.11.0")


def targets(config, key):
    entries = config.get(key)
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{PROJECT}: tool.gateburner.{key} must be a nonempty list")
    for value in entries:
        if not isinstance(value, str):
            raise ValueError(f"{PROJECT}: expected a path in tool.gateburner.{key}")
        name = value.partition("::")[0] if key != "audit_paths" else value
        path = PurePosixPath(name)
        if not name.strip() or name.startswith("-") or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"{PROJECT}: invalid audit path {value!r}")
        yield str(path)


def inputs(tree):
    entry = git("ls-tree", tree, "--", PROJECT)
    if not entry or entry.split()[0].decode() not in FILE_MODES:
        return set()
    raw = git("cat-file", "blob", f"{tree}:{PROJECT}")
    tools = tomllib.loads(raw.decode()).get("tool", {})
    if not isinstance(tools, dict):
        raise ValueError(f"{PROJECT}: invalid tool table")
    config = tools.get("gateburner", {})
    if not isinstance(config, dict):
        raise ValueError(f"{PROJECT}: invalid tool.gateburner table")
    if not {"audit_paths", "audit_tests", "audit_cuda_tests"}.intersection(config):
        return set()
    paths = {PROJECT, *targets(config, "audit_paths"), *targets(config, "audit_tests")}
    if "audit_cuda_tests" in config:
        paths.update(targets(config, "audit_cuda_tests"))
    return paths


def required(base, tip):
    """Include deletions, both sides of renames and changes to the audit itself."""
    paths = inputs(tip)
    if not paths:
        if inputs(base):
            raise ValueError(f"cannot remove the Gateburner audit from {PROJECT}")
        return False
    specs = [f":(literal){name}" for name in sorted(paths)]
    return bool(git("diff", "--name-only", "-z", "--no-renames", base, tip, "--", *specs))


def run(root, env, tip):
    """Use the active project interpreter, starting outside the checkout's import path."""
    print(f"{tip[:12]} Gateburner precision audit", file=sys.stderr, flush=True)
    clean = env.copy()
    for name in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        clean.pop(name, None)
    command = ["python", "-I"]
    installed = subprocess.check_output(
        [*command, "-c", "from importlib.metadata import version; print(version('gateburner'))"],
        cwd=root,
        env=clean,
        text=True,
    )
    if Version(installed.strip()) < MINIMUM:
        raise ValueError(f"activate a project environment with gateburner>={MINIMUM}")
    subprocess.run([*command, "-m", "gateburner", "audit"], cwd=root, env=clean, check=True)
