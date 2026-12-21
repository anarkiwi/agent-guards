"""Declaration parsing does not depend on the local checkout or network."""

from pathlib import Path

import pytest
from packaging.requirements import Requirement

from pypi_inputs import requirements


def test_project():
    text = """
[build-system]
requires = ["wheel"]
[project]
name = "our-app"
dependencies = ["first[extra]>=2", "local @ file:///tmp/pkg", "private", "our_app[test]"]
[project.optional-dependencies]
test = ["pytest; python_version >= '3.12'"]
[dependency-groups]
lint = ["black==25.1"]
dev = [{include-group = "lint"}, "tox"]
[tool.uv.sources]
Private = { workspace = true }
"""
    assert requirements(Path("pyproject.toml"), text) == {
        Requirement(r)
        for r in (
            "wheel",
            "first[extra]>=2",
            "pytest; python_version >= '3.12'",
            "black==25.1",
            "tox",
        )
    }


@pytest.mark.parametrize("name", ["requirements-dev.txt", "constraints/ci.in"])
def test_lines(name):
    text = """# comments
-e .
-r other.txt
-c /tmp/pins.txt
foo==1 \\
  --hash=sha256:123
other>=2, <3 # comment
pkg @ git+https://example.org/project
foo-${VERSION}
a-1-py3-none-any.whl
vendor-1.tar.gz
"""
    assert requirements(Path(name), text) == {Requirement("foo==1"), Requirement("other>=2,<3")}


def test_workflow():
    text = """
jobs:
  ci:
    steps:
      - run: |
          sudo python3 -m pip install --upgrade 'example>=2' -r file.txt -e .
          pip install ${{ matrix.package }} static==4
          pip install git+https://example.org/other
          python -m pip uninstall removed
      - run: pip install private
        env:
          PIP_INDEX_URL: https://example.org
  other:
    env:
      UV_INDEX: internal
    steps:
      - run: uv pip install hidden
"""
    assert requirements(Path(".github/workflows/test.yaml"), text) == {
        Requirement("example>=2"),
        Requirement("static==4"),
    }


def test_docker():
    text = """FROM python
RUN --mount=type=cache,target=/cache pip3 --no-cache-dir install -t dest a==1 && \\
    uv pip install b
RUN ["python", "-m", "pip", "install", "c!=1"]
RUN pip install -i https://example.org internal
ENV PIP_NO_INDEX=1
RUN pip install local
"""
    assert requirements(Path("tools/test.Dockerfile"), text) == {
        Requirement(r) for r in ("a==1", "b", "c!=1")
    }


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("requirements.txt", "internal\n--extra-index-url=https://proxy"),
        ("pyproject.toml", '[project]\ndependencies=["internal"]\n[[tool.uv.index]]\ndefault=true'),
        (
            "ci.yml",
            "env: {PIP_FIND_LINKS: ./local}\njobs: {a: {steps: [{run: pip install internal}]}}",
        ),
        ("Dockerfile", "RUN PIP_INDEX_URL=https://example.org pip install local"),
        ("Dockerfile", "RUN pip install --no-index --find-links . foo"),
        ("pyproject.toml", "[bad"),
        ("ci.yml", "{"),
        ("ci.yml", ""),
    ],
)
def test_skip(path, text):
    assert not requirements(Path(path), text)


@pytest.mark.parametrize(
    ("filename", "origin"),
    [
        ("uv.lock", 'source = {registry="https://pypi.org/simple/"}'),
        ("poetry.lock", ""),
    ],
)
def test_lockfile(filename, origin):
    text = f"""
[[package]]
name = "published"
version = "2.4"
{origin}
[[package]]
name = "other"
version = "7.8"
source = {{registry="https://example.org", url="https://example.org"}}
"""
    assert requirements(Path(filename), text) == {Requirement("published==2.4")}
