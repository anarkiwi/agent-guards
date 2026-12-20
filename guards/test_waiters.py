"""Tests for the waiter registry: validation, lookup of policy.json and command matching."""

import copy
import json
import shutil
from pathlib import Path

import pytest

import waiters

POLICY = json.loads(waiters.policy_path().read_text(encoding="utf-8"))


def mutated(change):
    policy = copy.deepcopy(POLICY)
    change(policy)
    return policy


def first_pattern(policy):
    return policy["waiters"][0]["replaces"][0]


@pytest.mark.parametrize(
    "change,message",
    [
        (lambda p: p.pop("waiters"), "waiters must be a non-empty list"),
        (lambda p: p["waiters"][0].update(name="Bad Name"), ".name must match"),
        (lambda p: p["waiters"][0].update(usage="pr-wait <PR>"), "usage must start with"),
        (lambda p: p["waiters"][0].pop("waits_for"), "waits_for must be"),
        (lambda p: p["waiters"][0]["exits"].pop("0"), "exits must map"),
        (lambda p: p["waiters"][0]["exits"].update(x="y"), "exits must map"),
        (lambda p: p["waiters"][0].update(replaces={}), "replaces must be a list"),
        (lambda p: first_pattern(p).update(extra=1), "keys must be among"),
        (lambda p: first_pattern(p).update(command=[]), ".command must be a non-empty list"),
        (lambda p: first_pattern(p).update(command=["gh", ""]), ".command must be"),
        (lambda p: first_pattern(p).update(any_flag="--x"), ".any_flag must be"),
        (lambda p: first_pattern(p).update(loop="forever"), ".loop must be one of"),
        (lambda p: first_pattern(p).pop("why"), ".why must be a non-empty string"),
        (lambda p: p["waiters"].append(copy.deepcopy(p["waiters"][0])), "names repeat"),
        (lambda p: p.pop("waiting"), "waiting must be an object"),
        (lambda p: p["waiting"].update(sleep_seconds=0), "sleep_seconds must be"),
        (lambda p: p["waiting"].update(filters=[]), "filters must be"),
        (lambda p: p["waiting"].update(probes=[]), "probes must be a non-empty list"),
        (
            lambda p: p["waiting"]["state_changing"].append("git"),
            f"state_changing[{len(POLICY['waiting']['state_changing'])}] must",
        ),
        (lambda p: p["waiting"]["probes"].append([]), "keys must be among"),
        (lambda p: p["waiting"]["probes"][0].update(waiter="nap"), "waiter must name one of"),
        (lambda p: p["waiting"].update(value_options=[]), "value_options must map"),
        (lambda p: first_pattern(p).update({"with": "nothing"}), ".with must be one of"),
        (lambda p: p["waiting"]["probes"][0].update(match="("), "must be a regular expression"),
        (lambda p: p["waiting"]["probes"][0].pop("what"), "with a match needs a `what`"),
        (lambda p: p["waiting"]["probes"][0].update(verbs=[]), "verbs must be"),
        (lambda p: p["waiting"]["probes"][0].update(suggest="pr-wait 1"), "suggest must start"),
        (lambda p: p["waiting"]["pid_waits"].append({"cmd": 1}), "keys must be among"),
        (lambda p: p["waiting"]["pid_waits"][0].update(any_prefix=""), "any_prefix must be"),
        (lambda p: p["waiting"]["watchers"].pop("why"), "watchers keys must be"),
        (lambda p: p["waiting"]["watchers"].update(why=""), "watchers.why must be"),
        (lambda p: p["waiting"]["watchers"]["waits"].append([]), "watchers.waits.1. must"),
        (lambda p: p["waiting"]["value_options"].update(gh="-R"), "value_options.gh must"),
    ],
)
def test_malformed_registry_is_refused(change, message):
    with pytest.raises(waiters.RegistryError, match=message.replace("[", r"\[")):
        waiters.Registry(mutated(change))


def test_value_options_are_optional():
    policy = mutated(lambda p: p["waiting"].pop("value_options"))
    registry = waiters.Registry(policy)
    assert list(registry.replaced(["gh", "pr", "merge", "1"]))


def test_policy_path_prefers_the_environment_then_the_installed_copy(tmp_path, monkeypatch):
    monkeypatch.delenv(waiters.POLICY_ENV, raising=False)
    assert waiters.policy_path() == Path(waiters.__file__).resolve().parent.parent / "policy.json"
    installed = tmp_path / "lib"
    installed.mkdir()
    shutil.copy(waiters.__file__, installed / "waiters.py")
    (installed / "policy.json").write_text("{}")
    namespace = {"__file__": str(installed / "waiters.py"), "__name__": "installed_waiters"}
    exec(  # pylint: disable=exec-used
        compile((installed / "waiters.py").read_text(), str(installed / "waiters.py"), "exec"),
        namespace,
    )
    assert namespace["policy_path"]() == installed / "policy.json"
    monkeypatch.setenv(waiters.POLICY_ENV, str(tmp_path / "p.json"))
    assert waiters.policy_path() == tmp_path / "p.json"


def test_load_caches_by_path(tmp_path):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(POLICY))
    assert waiters.load(path) is waiters.load(str(path))


@pytest.mark.parametrize(
    "token,flag,expected",
    [
        ("--watch", "--watch", True),
        ("--watch=1", "--watch", True),
        ("--watcher", "--watch", False),
        ("-af", "-f", True),
        ("--full", "-f", False),
        ("-a", "-f", False),
    ],
)
def test_flagged(token, flag, expected):
    assert waiters.flagged(token, flag) is expected


def test_positionals_skip_option_values_and_honour_double_dash():
    argv = ["gh", "-R", "o/r", "--json", "pr", "merge", "--", "-x"]
    assert waiters.positionals(argv, {"-R"}) == ["pr", "merge", "-x"]
    assert waiters.positionals(["cat", "-"], set()) == ["-"]


def test_matching_follows_the_basename_and_the_order_of_patterns():
    registry = waiters.load()
    assert [k for k, _ in registry.replaced(["/usr/bin/gh", "run", "watch", "1"])] == ["run:0"]
    assert not list(registry.replaced([]))
    assert registry.probe(["curl", "-s", "x"]) is not None
    assert registry.probe(["echo"]) is None
    assert registry.state_changing(["git", "-C", "r", "push"]) == ["git", "push"]
    assert registry.state_changing(["git", "status"]) is None


def test_messages_and_table_name_each_waiter():
    registry = waiters.load()
    for name, usage, waits_for, replaced in registry.table():
        assert usage == registry.waiters[name]["usage"] and waits_for
        assert replaced or name == "pkg"
    pkg = [row for row in registry.table() if row[0] == "pkg"][0]
    assert "`curl`" in pkg[3]
    probe = registry.probe(["curl"])
    assert "`agent-wait pkg" in registry.message(f"sleep:{probe}")
    assert "Polling `curl`" in registry.message(f"poll:{probe}")


def test_watchers_and_groups():
    registry = waiters.load()
    assert registry.watcher(["agent-wait", "list"]) == (True, True, False)
    assert registry.watcher(["/usr/local/bin/pr-wait", "5"]) == (True, False, False)
    assert registry.watcher(["agent-wait", "pid", "5"]) == (True, False, True)
    assert registry.watcher(["agent-wait", "cmd", "--", "x"]) == (True, False, True)
    assert registry.watcher(["agent-wait", "pr", "5", "--help"]) == (True, True, False)
    assert registry.watcher(["tail"]) == (False, False, False)
    assert registry.in_group("pid_waits", ["tail", "--pid=3", "-f", "/dev/null"])
    assert registry.in_group("pid_waits", ["kill", "-0", "3"])
    assert not registry.in_group("pid_waits", ["kill", "-9", "3"])
    assert registry.in_group("pid_waits", ["test", "-d", "/proc/3"])
    assert not registry.in_group("pid_waits", ["tail", "-f", "log"])


def test_suggestions_fill_fields_or_give_up():
    registry = waiters.load()
    argv = ["gh", "issue", "view", "5", "--json", "state"]
    assert registry.suggestion(registry.probe(argv), argv) == "agent-wait issue 5 --until closed"
    argv = ["gh", "issue", "list"]
    assert registry.suggestion(registry.probe(argv), argv) is None
    argv = ["gh", "pr", "view"]
    assert registry.suggestion(registry.probe(argv), argv) is None
    assert registry.suggestion(registry.probe(["curl", "x"]), ["curl", "x"]) is None
