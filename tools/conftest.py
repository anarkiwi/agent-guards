"""Puts the guards modules agent_wait imports on the path, as the installed layout does."""

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent / "guards"))
