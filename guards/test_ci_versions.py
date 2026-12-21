"""Tests for ci_versions: workflow parsing, version resolution, caching and comparison."""

import json
import os
import textwrap
import time

import pytest
from packaging.version import Version

import ci_versions
from ci_versions import download as real_download
from hooktest import shim

LAUNCHPAD = ci_versions.LAUNCHPAD
BLACK_PYPI = ci_versions.PYPI.format("black")
PYLINT_PYPI = ci_versions.PYPI.format("pylint")


def pypi(*versions, yanked=(), empty=()):
    releases = {v: [{"yanked": v in yanked}] for v in versions}
    releases.update({v: [] for v in empty})
    return json.dumps({"releases": releases})


def launchpad_url(tool, name):
    return (
        f"{LAUNCHPAD}/+archive/primary?ws.op=getPublishedSources&source_name={tool}"
        f"&exact_match=true&distro_series=https%3A%2F%2Fapi.launchpad.net%2F1.0%2Fubuntu%2F{name}"
        "&status=Published"
    )


README = (
    "| Image | Arch | YAML Label | Included Software |\n"
    "| Ubuntu 26.04<br>![badge](x) | x64 | `ubuntu-latest` or `ubuntu-26.04` | [u] |\n"
    "| Ubuntu 24.04 | x64 | `ubuntu-24.04` | [u] |\n"
    "GitHub Actions use the `-latest` YAML label (ex: `ubuntu-latest`).\n"
)
SERIES = json.dumps(
    {"entries": [{"version": "26.04", "name": "resolute"}, {"version": "24.04", "name": "noble"}]}
)
PAGES = {
    BLACK_PYPI: pypi("24.2.0", "25.1.0", "26.1.0", "26.2.0", "27.0b1", yanked={"26.2.0"}),
    PYLINT_PYPI: pypi("3.3.1", "4.2.0", "4.2.1"),
    ci_versions.RUNNER_README: README,
    f"{LAUNCHPAD}/series": SERIES,
    launchpad_url("black", "resolute"): json.dumps(
        {
            "entries": [
                {"source_package_version": "26.3.1-1"},
                {"source_package_version": "26.3.2-1ubuntu1"},
            ]
        }
    ),
    launchpad_url("black", "noble"): json.dumps(
        {"entries": [{"source_package_version": "24.2.0-1"}]}
    ),
}


@pytest.fixture(name="web")
def web_fixture(monkeypatch):
    """Serve PAGES in place of the network, recording every URL fetched."""
    fetched = []

    def serve(url):
        fetched.append(url)
        if url not in PAGES:
            raise OSError(f"no page {url}")
        return PAGES[url]

    monkeypatch.setattr(ci_versions, "download", serve)
    return fetched


def write(repo, path, text):
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(textwrap.dedent(text))


def workflow(repo, text, name="ci.yml"):
    write(repo, f".github/workflows/{name}", text)


def fake(tmp_path, name, output, status=0):
    """A fake tool on disk printing output for --version; return its command tuple."""
    path = shim(tmp_path / f"{name}-{abs(hash(output))}", f"echo '{output}'\nexit {status}")
    return (str(path),)


def ci(repo, path, tool_name="black"):
    return [str(req.version) for req in ci_versions.required(str(repo), path, tool_name)]


@pytest.mark.parametrize(
    "debian, expected",
    [
        ("26.3.1-1", "26.3.1"),
        ("1:26.3.1-1ubuntu2", "26.3.1"),
        ("3.3.4+dfsg-1", "3.3.4"),
        ("26.1.0~rc1-1", "26.1.0rc1"),
        ("24.2.0", "24.2.0"),
        ("garbage-1", None),
    ],
)
def test_upstream(debian, expected):
    found = ci_versions.upstream(debian)
    assert (str(found) if found else None) == expected


def test_pypi_releases_drop_yanked_and_empty():
    text = pypi("1.0", "2.0", yanked={"2.0"}, empty={"3.0"})
    assert ci_versions.pypi_releases(text) == ["1.0"]


def test_ubuntu_latest_needs_a_table_row():
    assert ci_versions.ubuntu_latest(README) == "26.04"
    with pytest.raises(ValueError):
        ci_versions.ubuntu_latest("GitHub uses `ubuntu-latest` (Ubuntu 26.04)\n")


@pytest.mark.parametrize(
    "spec, expected",
    [("", "26.1.0"), ("<26", "25.1.0"), (">=27.0b1", "27.0b1"), ("==26.2.*", None)],
)
def test_pip_version_is_newest_unyanked_release_matching(web, spec, expected):
    found = ci_versions.ci_version(ci_versions.Install("black", "pip", spec, None, "s"))
    assert (str(found) if found else None) == expected
    assert web == [BLACK_PYPI]


def test_exact_pin_needs_no_network(web):
    install = ci_versions.Install("black", "pip", "==23.1.0,>=20", None, "s")
    assert ci_versions.ci_version(install) == Version("23.1.0")
    assert not web


@pytest.mark.parametrize(
    "runner, expected", [("ubuntu-latest", "26.3.2"), ("ubuntu-24.04", "24.2.0")]
)
@pytest.mark.usefixtures("web")
def test_apt_version_is_newest_upstream_in_the_runner_series(runner, expected):
    install = ci_versions.Install("black", "apt", "", runner, "s")
    assert ci_versions.ci_version(install) == Version(expected)


@pytest.mark.usefixtures("web")
def test_apt_version_unknown_series_is_unresolved():
    install = ci_versions.Install("black", "apt", "", "ubuntu-30.04", "s")
    assert ci_versions.ci_version(install) is None


def test_lookup_caches_on_disk_for_a_day(web, monkeypatch):
    assert ci_versions.lookup(PYLINT_PYPI, ci_versions.pypi_releases)[-1] == "4.2.1"
    ci_versions.lookup.cache_clear()
    monkeypatch.setattr(ci_versions, "download", pytest.fail)
    assert ci_versions.lookup(PYLINT_PYPI, ci_versions.pypi_releases)[-1] == "4.2.1"
    assert web == [PYLINT_PYPI]


def test_lookup_refetches_a_stale_entry_and_falls_back_to_it(monkeypatch, offline):
    path = ci_versions.cache_file()
    os.makedirs(os.path.dirname(path))
    stale = {"at": time.time() - ci_versions.MAX_AGE - 1, "value": ["1.0"]}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({PYLINT_PYPI: stale}, handle)
    assert ci_versions.lookup(PYLINT_PYPI, ci_versions.pypi_releases) == ["1.0"]
    ci_versions.lookup.cache_clear()
    monkeypatch.setattr(ci_versions, "download", lambda url: pypi("2.0"))
    assert ci_versions.lookup(PYLINT_PYPI, ci_versions.pypi_releases) == ["2.0"]
    monkeypatch.setattr(ci_versions, "download", offline)
    ci_versions.lookup.cache_clear()
    assert ci_versions.lookup(PYLINT_PYPI, ci_versions.pypi_releases) == ["2.0"]


def test_lookup_without_network_or_cache_is_none(tmp_path):
    (tmp_path / "cache" / "agent-guards").mkdir(parents=True)
    (tmp_path / "cache" / "agent-guards" / "ci_versions.json").write_text("[not a dict")
    assert ci_versions.lookup(BLACK_PYPI, ci_versions.pypi_releases) is None


def test_malformed_page_counts_as_unreachable(monkeypatch):
    monkeypatch.setattr(ci_versions, "download", lambda url: "{}")
    assert ci_versions.lookup(BLACK_PYPI, ci_versions.pypi_releases) is None


def test_cache_write_failure_still_returns_the_value(tmp_path, monkeypatch):
    (tmp_path / "blocked").write_text("")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "blocked"))
    monkeypatch.setattr(ci_versions, "download", lambda url: pypi("1.0"))
    assert ci_versions.lookup(BLACK_PYPI, ci_versions.pypi_releases) == ["1.0"]


def test_cache_file_defaults_under_home(monkeypatch, tmp_path):
    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ci_versions.cache_file() == f"{tmp_path}/.cache/agent-guards/ci_versions.json"


def test_download_sends_a_generic_user_agent(tmp_path, monkeypatch):
    seen = []
    page = tmp_path / "page.json"
    page.write_text("{}")
    real_open = ci_versions.urllib.request.urlopen

    def spy(request, timeout):
        seen.append((request.get_header("User-agent"), timeout))
        return real_open(request, timeout=timeout)

    monkeypatch.setattr(ci_versions.urllib.request, "urlopen", spy)
    assert real_download(page.as_uri()) == "{}"
    assert seen == [("agent-guards", ci_versions.TIMEOUT)]


@pytest.mark.usefixtures("web")
def test_jobs_with_their_working_directories(repo):
    workflow(
        repo,
        """\
        defaults:
          run:
            working-directory: top
        jobs:
          apt:
            runs-on: ubuntu-latest
            defaults:
              run:
                working-directory: ./guards
            steps:
              - uses: actions/checkout@v7
              - run: sudo apt-get update && sudo apt-get install -y black clang-format
              - run: black --check .
          pip:
            runs-on: ubuntu-24.04
            steps:
              - run: python3 -m pip install -q "black<26" pylint==4.2.0
              - run: |
                  black --check .
                  python -m pylint ./*.py
              - run: black --check deep
                working-directory: top/deep
          later:
            runs-on: ubuntu-latest
            steps:
              - run: black --check late
                working-directory: late
              - run: pip install black
        """,
    )
    assert ci(repo, "guards/a.py") == ["26.3.2"]
    assert ci(repo, "top/a.py") == ["25.1.0"]
    assert ci(repo, "top/deep/x/a.py") == ["25.1.0"]
    assert ci(repo, "top", "pylint") == ["4.2.0"]
    assert not ci(repo, "elsewhere/a.py")
    assert not ci(repo, "late/a.py")
    assert ci_versions.directories(str(repo), "black") == ["guards", "late", "top", "top/deep"]


@pytest.mark.usefixtures("web")
def test_equal_depth_steps_disagreeing_report_both(repo):
    workflow(
        repo,
        """\
        jobs:
          a:
            runs-on: ubuntu-latest
            steps:
              - run: pip install black==24.2.0 && black .
          b:
            runs-on: ubuntu-latest
            steps:
              - run: pip install black==24.2.0 && black .
              - run: pip install black==25.1.0 && black .
        """,
    )
    assert ci(repo, "a.py") == ["24.2.0", "25.1.0"]


@pytest.mark.parametrize(
    "runs_on, step",
    [
        ("windows-latest", "apt-get install black"),
        ("[self-hosted, linux]", "apt-get install black"),
        ("ubuntu-latest", "pipx run black ."),
        ("ubuntu-latest", "echo no install"),
    ],
)
@pytest.mark.usefixtures("web")
def test_unmodelled_installs_impose_nothing(repo, runs_on, step):
    workflow(
        repo,
        f"""\
        jobs:
          j:
            runs-on: {runs_on}
            steps:
              - run: {step}
              - run: black .
        """,
    )
    assert not ci_versions.required(str(repo), "a.py", "black")


def test_unparseable_workflows_are_skipped(repo):
    workflow(repo, "jobs: [unclosed", "bad.yml")
    workflow(repo, "- a list", "list.yaml")
    workflow(repo, "jobs:\n  j: nope\n  k:\n    steps: [plain]\n", "odd.yml")
    write(repo, ".github/workflows/README.md", "jobs:\n")
    assert not ci_versions.uses(str(repo))


@pytest.mark.parametrize(
    "install",
    [
        "uv pip install black==24.2.0",
        "uv tool install 'black[d]==24.2.0'",
        "pipx install black==24.2.0",
        "pip3 install --index-url https://x black==24.2.0",
        "apt-get install black=24.2.0-1",
        "pip install -r requirements.txt",
        "pip install -rrequirements.txt -c constraints.txt",
        "pip install --requirement=requirements.txt",
        "pip install -e .[dev]",
        "pip install ./pkg[lint]",
        "pip install --group lint",
        "pip install --group pkg:lint",
    ],
)
@pytest.mark.usefixtures("web")
def test_install_forms(repo, install):
    write(repo, "requirements.txt", "-r nested/more.txt  # nested\n")
    write(
        repo, "nested/more.txt", "pytest\nblack>=24 \\\n  ,<25 ; python_version>'3'\n-r more.txt\n"
    )
    write(repo, "constraints.txt", "black==24.2.0\npylint<1\n")
    pyproject = """\
        [project]
        name = "Pkg"
        dependencies = ["requests"]
        [project.optional-dependencies]
        dev = ["pkg[lint]"]
        lint = ["black==24.2.0", "not a requirement !"]
        [dependency-groups]
        lint = [{include-group = "fmt"}, "pytest"]
        fmt = ["black==24.2.0", {include-group = "lint"}]
        """
    write(repo, "pyproject.toml", pyproject)
    write(repo, "pkg/pyproject.toml", pyproject)
    workflow(
        repo,
        f"""\
        jobs:
          j:
            runs-on: ubuntu-latest
            steps:
              - run: {json.dumps(install)}
              - run: black .
        """,
    )
    assert ci(repo, "a.py") == ["24.2.0"]


@pytest.mark.usefixtures("web")
def test_constraint_alone_installs_nothing(repo):
    write(repo, "constraints.txt", "black==24.2.0\n")
    workflow(
        repo,
        """\
        jobs:
          j:
            runs-on: ubuntu-latest
            steps:
              - run: pip install -c constraints.txt -r missing.txt pytest
              - run: black .
        """,
    )
    assert not ci_versions.required(str(repo), "a.py", "black")


@pytest.mark.parametrize(
    "uses, options, expected",
    [
        ("psf/black@stable", "", ["26.1.0"]),
        ("psf/black@24.2.0", "", ["24.2.0"]),
        ("psf/black@main", "", []),
        ("psf/black@stable", "version: '~= 25.1'", ["25.1.0"]),
        ("psf/black@stable", "version: 24.1.0", ["24.1.0"]),
        ("psf/black@stable", "src: './src ./tests'", []),
    ],
)
@pytest.mark.usefixtures("web")
def test_black_action(repo, uses, options, expected):
    workflow(
        repo,
        f"""\
        jobs:
          j:
            runs-on: ubuntu-latest
            steps:
              - uses: {uses}
                with:
                  {options or "options: none"}
        """,
    )
    assert ci(repo, "a.py") == expected
    if "src" in options:
        assert ci(repo, "tests/a.py") == ["26.1.0"]


@pytest.mark.parametrize("step", ["uses: pre-commit/action@v3.0.1", "run: pre-commit run -a"])
@pytest.mark.usefixtures("web")
def test_pre_commit_hooks(repo, step):
    write(
        repo,
        ".pre-commit-config.yaml",
        """\
        repos:
          - repo: https://github.com/psf/black-pre-commit-mirror
            rev: 24.2.0
          - repo: https://github.com/PyCQA/pylint.git
            rev: v3.3.1
          - repo: https://github.com/other/thing
            rev: v1
        """,
    )
    workflow(repo, f"jobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - {step}\n")
    assert ci(repo, "a.py") == ["24.2.0"]
    assert ci(repo, "sub/a.py", "pylint") == ["3.3.1"]


@pytest.mark.usefixtures("web")
def test_pre_commit_without_config_imposes_nothing(repo):
    workflow(repo, "jobs:\n  j:\n    steps:\n      - run: pre-commit run\n")
    assert not ci_versions.uses(str(repo))


def test_installed_reads_the_version_line(tmp_path):
    assert ci_versions.installed(fake(tmp_path, "b", "black, 24.2.0 (compiled: no)")) == Version(
        "24.2.0"
    )
    assert ci_versions.installed(fake(tmp_path, "p", "pylint 3.3.1\nastroid 3.3.5")) == Version(
        "3.3.1"
    )
    assert ci_versions.installed(fake(tmp_path, "f", "black, 24.2.0", status=1)) is None
    assert ci_versions.installed((str(tmp_path / "absent"),)) is None


def pinned(repo, version="24.2.0"):
    workflow(
        repo,
        f"""\
        jobs:
          j:
            runs-on: ubuntu-latest
            steps:
              - run: pip install black=={version} && black .
        """,
    )


def test_mismatch_matching_version_passes(repo, tmp_path):
    pinned(repo)
    assert (
        ci_versions.mismatch(str(repo), "a.py", "black", fake(tmp_path, "b", "black, 24.2.0"))
        is None
    )


def test_mismatch_names_both_versions_and_the_fix(repo, tmp_path):
    pinned(repo)
    found = ci_versions.mismatch(str(repo), "a.py", "black", fake(tmp_path, "b", "black, 23.1.0"))
    assert found.complaint == (
        "black 23.1.0 is installed but CI (.github/workflows/ci.yml job j: pip install "
        "black==24.2.0) uses black 24.2.0"
    )
    assert found.fix == "pip install black==24.2.0"


def test_mismatch_missing_tool(repo, tmp_path):
    pinned(repo)
    found = ci_versions.mismatch(str(repo), "a.py", "black", (str(tmp_path / "absent"),))
    assert found.complaint.startswith("black is not installed but CI")


def test_mismatch_outside_ci_coverage_passes(repo, tmp_path):
    assert ci_versions.mismatch(str(repo), "a.py", "black", (str(tmp_path / "absent"),)) is None


def test_mismatch_unresolved_version_fails_closed(repo):
    workflow(repo, "jobs:\n  j:\n    steps:\n      - run: pip install black && black .\n")
    found = ci_versions.mismatch(str(repo), "a.py", "black")
    assert "could not be resolved" in found.complaint
    assert "pypi.org" in found.fix


@pytest.mark.usefixtures("web")
def test_mismatch_conflicting_ci_versions(repo):
    workflow(
        repo,
        """\
        jobs:
          a:
            steps:
              - run: pip install black==24.2.0 && black .
          b:
            steps:
              - run: pip install black==25.1.0 && black .
        """,
    )
    found = ci_versions.mismatch(str(repo), "", "black")
    assert found.complaint.startswith("CI runs black over . at more than one version: 24.2.0 (")
    assert found.fix == "make CI run one black version over ."


def test_mismatch_without_its_modules_fails_closed_only_where_ci_runs(repo, monkeypatch):
    monkeypatch.setattr(ci_versions, "MISSING", "yaml")
    assert ci_versions.mismatch(str(repo), "a.py", "black") is None
    pinned(repo)
    found = ci_versions.mismatch(str(repo), "a.py", "black")
    assert "needs the Python module yaml" in found.complaint
    assert "python3-yaml" in found.fix


@pytest.mark.usefixtures("web")
def test_main_lists_each_directory(repo, capsys):
    workflow(
        repo,
        """\
        jobs:
          j:
            runs-on: ubuntu-latest
            steps:
              - run: pip install black==24.2.0 pylint
              - run: black --check .
                working-directory: sub
              - run: pylint .
        """,
    )
    assert ci_versions.main([str(repo)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "black sub: 24.2.0 (.github/workflows/ci.yml job j: pip install black==24.2.0 pylint)",
        "pylint .: 4.2.1 (.github/workflows/ci.yml job j: pip install black==24.2.0 pylint)",
    ]
