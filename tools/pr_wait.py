#!/usr/bin/python3
"""pr-wait: the compatibility name of `agent-wait pr`, with the same arguments, exit codes
and cleanup after a merge; its lines start `pr-wait:`."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_wait  # pylint: disable=wrong-import-position


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    return agent_wait.main(["pr", *argv], prog="pr-wait")


if __name__ == "__main__":
    sys.exit(main())
