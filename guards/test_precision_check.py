"""Check precision changes against the Git objects seen at each hook."""

import sys

import pre_commit
import pre_push
import precision_check
import ref_transaction
import test_pre_push as push
import test_ref_transaction as txn
from hooktest import stage

PATH = "kernel.py"
WIDE = "import numpy as np\n\nx = np.zeros(8)\n"
SINGLE = WIDE.replace("(8)", "(8, dtype=np.float32)")


def test_fingerprint_counts():
    before = WIDE.encode()
    shifted = b"# Workspace\n" + before
    assert not precision_check.check(PATH, before, shifted)
    assert not precision_check.check(PATH, before, SINGLE.encode())
    duplicate = shifted + b"y = np.zeros(8)\n"
    errors = precision_check.check(PATH, before, duplicate)
    assert len(errors) == 1 and "kernel.py:5" in errors[0]
    assert precision_check.check(PATH, before, before.replace(b"zeros", b"ones"))


def test_malformed_source():
    invalid = b"def broken("
    assert precision_check.check(PATH, b"", invalid)
    assert not precision_check.check(PATH, invalid, SINGLE.encode())
    assert precision_check.check(PATH, invalid, WIDE.encode())


def test_staged_only(repo):
    stage(repo, PATH, WIDE)
    (repo / PATH).write_text(SINGLE, encoding="utf-8")
    _, errors = pre_commit.findings(repo)
    assert "kernel.py:3" in "\n".join(errors)
    push.commit(repo, PATH, WIDE)
    stage(repo, PATH, WIDE + "y = 1\n")
    (repo / PATH).write_text(WIDE + "y = np.ones(2)\n", encoding="utf-8")
    assert pre_commit.findings(repo) == (1, [])


def test_reference_transaction(repo, monkeypatch):
    monkeypatch.chdir(repo)
    base = push.commit(repo, PATH, WIDE)
    edited = txn.commit(repo, {PATH: WIDE + "y = 1\n"}, [base])
    assert not ref_transaction.findings(txn.update(base, edited), repo)
    removed = txn.commit(repo, {PATH: SINGLE}, [edited])
    restored = txn.commit(repo, {PATH: WIDE + "y = 1\n"}, [removed])
    errors = ref_transaction.findings(txn.update(base, restored), repo)
    assert restored[:12] in "\n".join(errors)
    assert "kernel.py:3" in "\n".join(errors)


def test_outgoing_blobs(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    base = push.commit(repo, PATH, WIDE)
    edited = push.commit(repo, PATH, WIDE + "y = 1\n")
    bad = push.commit(repo, PATH, WIDE + "y = np.ones(2)\n")
    stage(repo, PATH, SINGLE)
    assert pre_push.main(["origin"], push.update(edited, base)) == 0
    assert pre_push.main(["origin"], push.update(bad, edited)) == 1
    error = capsys.readouterr().err
    assert "kernel.py:4" in error and "precision" in error.lower()


def test_missing_analyzer(monkeypatch):
    monkeypatch.setitem(sys.modules, "gateburner", None)
    assert "unavailable" in precision_check.check(PATH, b"", SINGLE.encode())[0]


def test_merge_counts():
    wide = WIDE.encode()
    assert not precision_check.check(PATH, SINGLE.encode(), wide, wide)
    assert precision_check.check(PATH, wide, wide + wide, wide)
