"""Verify newly required releases against the public PyPI installer index."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename

from ref_transaction import read_blobs
from pypi_inputs import requirements


def releases(name):
    """Read non-yanked wheels and source distributions visible to installers."""
    request = Request(
        f"https://pypi.org/simple/{name}/",
        headers={"Accept": "application/vnd.pypi.simple.v1+json", "Accept-Encoding": "gzip"},
    )
    try:
        with urlopen(request, timeout=10) as response:
            body = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
    except HTTPError as exc:
        if exc.code == 404:
            return set()
        raise
    versions = set()
    for item in json.loads(body)["files"]:
        if item.get("yanked", False) is not False:
            continue
        filename = item["filename"]
        parse = parse_wheel_filename if filename.endswith(".whl") else parse_sdist_filename
        try:
            package, version, *_ = parse(filename)
        except ValueError:
            continue
        if package == name:
            versions.add(version)
    return versions


def check_project(item):
    name, requested = item
    try:
        versions = releases(name)
    except (OSError, EOFError, ValueError, KeyError, TypeError) as exc:
        return [f"Cannot verify {name} on PyPI ({exc}). Retry when the index is available."]
    return [
        f"{path}: PyPI has no non-yanked distribution matching {req}"
        for path, req in requested
        if not any(req.specifier.filter(versions))
    ]


def verify(changes):
    """Batch object reads and issue at most one request per changed project."""
    blobs = read_blobs(blob for _, old, new in changes for blob in (old, new) if blob)
    projects = defaultdict(list)
    for path, old, new in changes:
        previous = requirements(path, blobs[old].decode()) if old else set()
        for req in requirements(path, blobs[new].decode()) - previous:
            projects[canonicalize_name(req.name)].append((path, req))
    if not projects:
        return
    print(f"agent-guards: checking {len(projects)} PyPI project(s)", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=4) as pool:
        errors = [error for group in pool.map(check_project, projects.items()) for error in group]
    if errors:
        raise ValueError("\n".join(errors))
