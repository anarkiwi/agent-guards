"""Local full-check results shared by agent-wait and pre-push."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import commits

STRAIN = re.compile(
    r"-q|-v|-n=?auto|--cov(?:=[^ ]+)?|--cov-branch|--cov-context=test|--cov-fail-under=0"
    r"|--dist=worksteal|--strain"
)
ENVIRONMENT = """
import importlib.metadata as md, sys
print(sys.executable, sys.version, sorted((d.name, d.version) for d in md.distributions()))
"""


def full_check(command):
    if command == ["pysayme", "check", "--behaviour"]:
        return "pysayme"
    if command[0] != "pytest" or "--strain" not in command or os.getenv("PYTEST_ADDOPTS"):
        return None
    args = command[1:]
    if "-n" in args:
        index = args.index("-n")
        if args[index : index + 2] == ["-n", "auto"]:
            del args[index : index + 2]
    if all(STRAIN.fullmatch(arg) for arg in args):
        return "pytest"
    return None


def fingerprint(tool):
    """Identify the active tool, Python and installed distributions."""
    executable = shutil.which(tool)
    if not executable:
        return None
    python = Path(executable).with_name("python3")
    result = subprocess.check_output([python, "-I", "-c", ENVIRONMENT], timeout=3)
    digest = hashlib.sha256(result)
    digest.update(Path(executable).read_bytes())
    for key in (
        "PYTHONPATH",
        "PYTEST_ADDOPTS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "COVERAGE_RCFILE",
    ):
        digest.update(repr((key, os.getenv(key))).encode())
    return digest.hexdigest()


def snapshot(tool):
    """Accept staged changes only when the full checkout matches the index."""
    if (
        commits.git(".", "diff-files", "--quiet") != b""
        or commits.git(".", "ls-files", "--others", "--exclude-standard", "--", ":/") != b""
    ):
        return None
    tree = commits.git(".", "write-tree", text=True)
    if not tree:
        return None
    common = commits.git(".", "rev-parse", "--path-format=absolute", "--git-common-dir", text=True)
    prefix = commits.git(".", "rev-parse", "--show-prefix", text=True)
    if not common or prefix is None:
        return None
    directory = prefix.rstrip("\n")
    name = hashlib.sha256(directory.encode()).hexdigest()
    path = Path(common.strip()) / "agent-guards" / "checks" / tree.strip() / tool / name
    return path, directory, fingerprint(tool)


def start(command):
    tool = full_check(command)
    if tool:
        try:
            return snapshot(tool)
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def finish(before, code, log, offset):
    """Publish a completed verdict atomically, ignoring partial and interrupted runs."""
    if not before:
        return
    path, directory, identity = before
    tool = path.parent.name
    try:
        if code not in (0, 1) or not identity or snapshot(tool) != before:
            return
        if code:
            with log.open("rb") as stream:
                stream.seek(offset)
                if tool == "pytest":
                    if not any(
                        b"pyteastrainer: RED" in line and b"(warn only)" not in line
                        for line in stream
                    ):
                        return
                elif not stream.peek(1) or any(
                    b"Traceback (most recent call last)" in line for line in stream
                ):
                    return
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
            json.dump([directory, identity, code, str(log.resolve())], tmp)
        os.replace(tmp.name, path)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"agent-wait: could not save check: {exc}", file=sys.stderr)


def verified(common, tree):
    """Reject only matching failures and return directories with a full PySayMe pass."""
    passed = set()
    for tool in ("pytest", "pysayme"):
        folder = Path(common) / "agent-guards" / "checks" / tree / tool
        if not folder.is_dir():
            continue
        try:
            current = fingerprint(tool)
            for path in folder.iterdir():
                directory, identity, code, log = json.loads(path.read_text())
                if not current or identity != current:
                    continue
                if code == 1:
                    raise RuntimeError(
                        f"{tool} failed in {directory or '.'} for this tree. See {log}."
                        " Fix or rerun the full check."
                    )
                if tool == "pysayme" and code == 0:
                    passed.add(Path(directory))
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            continue
    return passed
