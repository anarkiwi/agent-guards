"""Advisory PySayMe behaviour scan of changed files in an outgoing snapshot."""

import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import tomllib

BUDGET = 3.0


def projects(root, paths, passed):
    groups = {}
    for path in sorted(paths):
        for parent in path.parents:
            groups.setdefault(parent, [])
            if groups[parent] is None:
                continue
            if not groups[parent]:
                project = root / parent / "pyproject.toml"
                if (
                    project.is_symlink()
                    or not project.is_file()
                    or "pysayme" not in tomllib.loads(project.read_text()).get("tool", {})
                ):
                    groups[parent] = None
                    continue
            groups[parent].append(str(path.relative_to(parent)))
            break
    return {parent: files for parent, files in groups.items() if files and parent not in passed}


def scan(root, paths, env, passed, remaining):
    """Bound the whole advisory scan, including PySayMe workers."""
    started = time.monotonic()
    try:
        for parent, files in projects(root, paths, passed).items():
            tool = shutil.which("pysayme")
            if not tool:
                print("agent-guards: partial scan skipped, install pysayme", file=sys.stderr)
                break
            command = [Path(tool).with_name("python3"), "-I", Path(__file__).resolve(), *files]
            print(
                f"agent-guards: PySayMe {parent} ({len(files)} changed files, advisory)",
                file=sys.stderr,
            )
            with subprocess.Popen(
                command, cwd=root / parent, env=env, start_new_session=True
            ) as proc:
                try:
                    code = proc.wait(timeout=remaining - (time.monotonic() - started))
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    print(
                        "agent-guards: partial scan budget exhausted, leaving full check to CI",
                        file=sys.stderr,
                    )
                    break
                if code:
                    print("agent-guards: partial scan incomplete", file=sys.stderr)
    except (OSError, ValueError, TypeError) as exc:
        print(f"agent-guards: partial scan skipped: {exc}", file=sys.stderr)
    return max(0, remaining - (time.monotonic() - started))


def advise(files):
    from pysayme import config, gate  # pylint: disable=import-outside-toplevel

    cfg = config.load_config(behaviour=True, trace=False, progress=False, jobs=2)
    cfg.roots = [f for f in files if any(Path(f).is_relative_to(root) for root in cfg.roots)]
    if cfg.roots:
        for key, message in gate.report(cfg).items():
            if key not in cfg.allow:
                print(f"agent-guards warning: {message}", file=sys.stderr)


if __name__ == "__main__":
    advise(sys.argv[1:])
