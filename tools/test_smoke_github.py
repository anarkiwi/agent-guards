"""Read-only smoke of the GitHub kinds against finished public targets in
anarkiwi/agent-guards, with the real gh: run with AGENT_WAIT_SMOKE=1 and gh logged in.
Nothing on GitHub is created or changed."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import watch_core as core

REPO = "anarkiwi/agent-guards"
AGENT_WAIT = str(Path(__file__).resolve().parent / "agent_wait.py")

pytestmark = pytest.mark.skipif(
    os.environ.get("AGENT_WAIT_SMOKE") != "1", reason="set AGENT_WAIT_SMOKE=1 to reach GitHub"
)


@pytest.mark.parametrize(
    "argv,code,outcome",
    [
        (["issue", "1"], core.OK, "CLOSED"),
        (["issue", "1", "--until", "comment"], core.CLOSED, "CLOSED"),
        (["pr", "10"], core.OK, "MERGED"),
        (["review", "10", "--until", "approved"], core.CLOSED, "MERGED"),
        (["run", "ci.yml@v0.7.0"], core.OK, "SUCCESS"),
        (["run", "release.yml@main", "--latest"], core.OK, "SUCCESS"),
        (["release", "v0.7.0"], core.OK, "PUBLISHED"),
        (["release", "v0.7.0", "--asset", "no-such-asset"], core.TIMEOUT, "TIMEOUT"),
    ],
)
def test_finished_public_targets(argv, code, outcome):
    proc = subprocess.run(
        [sys.executable, AGENT_WAIT, *argv, "-R", REPO, "--timeout", "3", "--interval", "1"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == code, proc.stdout + proc.stderr
    assert proc.stdout.strip().splitlines()[-1].startswith(f"agent-wait: {outcome}: https://")
