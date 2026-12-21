"""Check registry responses and Git deltas without live network access."""

import gzip
import io
import json
from urllib.error import HTTPError

import pytest
from packaging.version import Version

from hooktest import git, stage
import pre_push
import pypi_check
from test_pre_push import commit, update


def test_simple_index(monkeypatch):
    files = [
        {"filename": "my_pkg-1.0-py3-none-any.whl", "yanked": False},
        {"filename": "my_pkg-1.1.tar.gz"},
        {"filename": "my_pkg-2.1.tar.gz", "yanked": "withdrawn"},
        {"filename": "my_pkg-2.2.tar.gz", "yanked": ""},
        {"filename": "some_other_pkg-3.zip"},
        {"filename": "my_pkg-4.tar.gz.asc"},
    ]

    def index(request, timeout):
        assert timeout > 0
        assert request.full_url == "https://pypi.org/simple/my-pkg/"
        response = io.BytesIO(gzip.compress(json.dumps({"files": files}).encode()))
        response.headers = {"Content-Encoding": "gzip"}
        return response

    monkeypatch.setattr(pypi_check, "urlopen", index)
    assert pypi_check.releases("my-pkg") == {Version("1.0"), Version("1.1")}


@pytest.mark.parametrize("status, message", [(404, "no non-yanked"), (503, "Cannot verify")])
def test_index_failure(repo, monkeypatch, capsys, status, message):
    def unavailable(request, timeout):
        assert timeout > 0
        raise HTTPError(request.full_url, status, "missing", {}, None)

    monkeypatch.chdir(repo)
    monkeypatch.setattr(pypi_check, "urlopen", unavailable)
    tip = commit(repo, "requirements.txt", "sample==4\n")
    assert pre_push.main(["origin"], update(tip)) == 1
    assert message in capsys.readouterr().err


def test_only_new_requirements(repo, monkeypatch, capsys):
    calls = []

    def available(name):
        calls.append(name)
        return {Version("1.5"), Version("2.0rc1")}

    monkeypatch.chdir(repo)
    monkeypatch.setattr(pypi_check, "releases", available)
    commit(repo, "requirements.txt", "untouched==2\nremoved==0\n")
    git(repo, "fetch", ".", "main:refs/remotes/origin/main")
    docs = commit(repo, "requirements.txt", "untouched == 2 # comment\n")
    assert pre_push.main(["origin"], update(docs)) == 0
    assert not calls
    stage(repo, "pyproject.toml", '[project]\ndependencies=["My_pkg>=1,<2"]\n')
    tip = commit(repo, "requirements.txt", "my-pkg==2.0\n")
    stage(repo, "requirements.txt", "my-pkg==1.5\n")
    assert pre_push.main(["origin"], update(tip) + update(tip, docs)) == 1
    assert calls == ["my-pkg"]
    assert (
        "requirements.txt: PyPI has no non-yanked distribution matching my-pkg==2.0"
        in capsys.readouterr().err
    )
    fixed = commit(repo, "requirements.txt", "my-pkg==1.5\n")
    assert pre_push.main(["origin"], update(fixed)) == 0
    assert calls == ["my-pkg", "my-pkg"]
