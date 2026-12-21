"""Resolve Cargo edition inheritance without fetching or building dependencies."""

import tomllib
from pathlib import Path


def edition(repo, path):
    """Return the package edition, or None for standalone rustfmt defaults."""
    root = Path(repo).absolute()
    inherited = False
    for directory in (root / path).parents:
        manifest = directory / "Cargo.toml"
        if manifest.is_file():
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            if not inherited and "package" in data:
                package = data["package"]
                value = package.get("edition", "2015")
                if isinstance(value, str):
                    return value
                inherited = True
                if "workspace" in package:
                    workspace = directory / package["workspace"] / "Cargo.toml"
                    data = tomllib.loads(workspace.read_text(encoding="utf-8"))
            if "workspace" in data:
                if inherited:
                    return data["workspace"]["package"]["edition"]
                return None
        if directory == root:
            break
    if inherited:
        raise ValueError("missing workspace edition")
    return None
