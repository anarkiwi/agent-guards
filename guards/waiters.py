#!/usr/bin/python3
"""The waiter registry: policy.json's `waiters` and `waiting` sections, and matching of
parsed shell commands against the hand-rolled waits each waiter replaces. Shared by
wait_guard.py, agent-wait and render.py, which validates it with check()."""

import functools
import json
import os
import re
from pathlib import Path

QUEUE_LIMIT = 15 * 60
POLICY_ENV = "AGENT_GUARDS_POLICY"
NAME = re.compile(r"[a-z][a-z0-9-]*")
LOOPS = ("polling", "any")
PATTERN_KEYS = frozenset({"command", "any_flag", "unless_flag", "loop", "with", "what", "why"})
PROBE_KEYS = frozenset({"command", "match", "waiter", "what", "verbs", "suggest", "why"})
FIELD = re.compile(r"\{(\w+)\}")
MATCHER_KEYS = frozenset({"command", "any_flag", "any_prefix"})
WATCHER_KEYS = frozenset({"commands", "except", "waits", "why"})
GROUPS = ("pid_waits",)
BACKGROUND = "run in the background (Claude: the Bash tool's run_in_background)"


class RegistryError(ValueError):
    """policy.json's waiter registry is malformed."""


def policy_path():
    """The policy file: $AGENT_GUARDS_POLICY, else policy.json beside this module (the
    installed layout), else the checkout's root policy.json."""
    if os.environ.get(POLICY_ENV):
        return Path(os.environ[POLICY_ENV])
    here = Path(__file__).resolve().parent
    beside = here / "policy.json"
    return beside if beside.exists() else here.parent / "policy.json"


def _words(value, where):
    if not isinstance(value, list) or not value or not all(isinstance(w, str) and w for w in value):
        raise RegistryError(f"{where} must be a non-empty list of strings")


def _command_entry(entry, where, allowed, lists):
    """Check an entry naming a command: only allowed keys, and lists of words."""
    if not isinstance(entry, dict) or set(entry) - allowed:
        raise RegistryError(f"{where} keys must be among {sorted(allowed)}")
    for key in ("command", *lists):
        if key == "command" or key in entry:
            _words(entry.get(key), f"{where}.{key}")


def _pattern(pattern, where):
    _command_entry(pattern, where, PATTERN_KEYS, ("any_flag", "unless_flag"))
    if "loop" in pattern and pattern["loop"] not in LOOPS:
        raise RegistryError(f"{where}.loop must be one of {LOOPS}")
    if "with" in pattern and pattern["with"] not in GROUPS:
        raise RegistryError(f"{where}.with must be one of {GROUPS}")
    for key in ("what", "why"):
        if not isinstance(pattern.get(key), str) or not pattern[key]:
            raise RegistryError(f"{where}.{key} must be a non-empty string")


def _waiter(waiter, where):
    name = waiter.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise RegistryError(f"{where}.name must match {NAME.pattern}")
    if not str(waiter.get("usage", "")).startswith(f"agent-wait {name}"):
        raise RegistryError(f"{where}.usage must start with `agent-wait {name}`")
    if not isinstance(waiter.get("waits_for"), str) or not waiter["waits_for"]:
        raise RegistryError(f"{where}.waits_for must be a non-empty string")
    exits = waiter.get("exits")
    if not isinstance(exits, dict) or "0" not in exits or not all(k.isdigit() for k in exits):
        raise RegistryError(f"{where}.exits must map exit codes, 0 included, to outcomes")
    if not isinstance(waiter.get("replaces"), list):
        raise RegistryError(f"{where}.replaces must be a list")
    for i, pattern in enumerate(waiter["replaces"]):
        _pattern(pattern, f"{where}.replaces[{i}]")


def _regex(text, where):
    try:
        re.compile(text)
    except (re.error, TypeError) as err:
        raise RegistryError(f"{where} must be a regular expression: {err}") from err


def _watchers(watchers):
    if not isinstance(watchers, dict) or set(watchers) != WATCHER_KEYS:
        raise RegistryError(f"waiting.watchers keys must be {sorted(WATCHER_KEYS)}")
    _words(watchers["commands"], "waiting.watchers.commands")
    _words(watchers["except"], "waiting.watchers.except")
    for i, words in enumerate(watchers["waits"]):
        _words(words, f"waiting.watchers.waits[{i}]")
    if not isinstance(watchers["why"], str) or not watchers["why"]:
        raise RegistryError("waiting.watchers.why must be a non-empty string")


def check(policy):
    """Raise RegistryError unless policy's `waiters` and `waiting` sections are well formed."""
    waiters, waiting = policy.get("waiters"), policy.get("waiting")
    if not isinstance(waiters, list) or not waiters:
        raise RegistryError("waiters must be a non-empty list")
    for i, waiter in enumerate(waiters):
        _waiter(waiter, f"waiters[{i}]")
    names = [w["name"] for w in waiters]
    if len(set(names)) != len(names):
        raise RegistryError(f"waiter names repeat: {names}")
    _waiting(waiting, names)


def _probe(probe, where, names):
    _command_entry(probe, where, PROBE_KEYS, ("verbs",))
    if probe.get("waiter") not in names:
        raise RegistryError(f"{where}.waiter must name one of {names}")
    if "match" in probe:
        _regex(probe["match"], f"{where}.match")
        if not isinstance(probe.get("what"), str) or not probe["what"].startswith("`"):
            raise RegistryError(f"{where} with a match needs a `what` example")
    if not str(probe.get("suggest", f"agent-wait {probe['waiter']}")).startswith(
        f"agent-wait {probe['waiter']}"
    ):
        raise RegistryError(f"{where}.suggest must start with its waiter")


def _waiting(waiting, names):
    if not isinstance(waiting, dict):
        raise RegistryError("waiting must be an object")
    seconds = waiting.get("sleep_seconds")
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        raise RegistryError("waiting.sleep_seconds must be a positive number")
    _words(waiting.get("filters"), "waiting.filters")
    for key in ("state_changing", "probes"):
        if not isinstance(waiting.get(key), list) or not waiting[key]:
            raise RegistryError(f"waiting.{key} must be a non-empty list")
    for i, words in enumerate(waiting["state_changing"]):
        _words(words, f"waiting.state_changing[{i}]")
    for i, probe in enumerate(waiting["probes"]):
        _probe(probe, f"waiting.probes[{i}]", names)
    for i, matcher in enumerate(waiting.get("pid_waits") or []):
        _command_entry(matcher, f"waiting.pid_waits[{i}]", MATCHER_KEYS, ("any_flag", "any_prefix"))
    _watchers(waiting.get("watchers"))
    options = waiting.get("value_options", {})
    if not isinstance(options, dict):
        raise RegistryError("waiting.value_options must map commands to option lists")
    for command, opts in options.items():
        _words(opts, f"waiting.value_options.{command}")


def flagged(token, flag):
    """Whether token sets flag: `--long` or `--long=v`, or a short flag alone or clustered."""
    if flag.startswith("--"):
        return token == flag or token.startswith(flag + "=")
    return token.startswith("-") and not token.startswith("--") and flag[1:] in token[1:]


def positionals(argv, value_options):
    """The non-option words of argv after its command, skipping option values."""
    words, i = [], 1
    while i < len(argv):
        token = argv[i]
        if token == "--":
            return words + argv[i + 1 :]
        if token.startswith("-") and token != "-":
            i += 2 if token in value_options else 1
            continue
        words.append(token)
        i += 1
    return words


class Registry:
    """A loaded, checked waiter registry."""

    def __init__(self, policy):
        check(policy)
        self.waiting = policy["waiting"]
        self.waiters = {w["name"]: w for w in policy["waiters"]}
        self.sleep_seconds = self.waiting["sleep_seconds"]
        self.filters = frozenset(self.waiting["filters"])

    def _matches(self, words, argv):
        if not argv or os.path.basename(argv[0]) != words[0]:
            return False
        options = frozenset(self.waiting.get("value_options", {}).get(words[0], ()))
        return positionals(argv, options)[: len(words) - 1] == words[1:]

    def _accepts(self, matcher, argv):
        """Whether argv runs matcher's command with one of its flags and argument prefixes."""
        if not self._matches(matcher["command"], argv):
            return False
        args = argv[1:]
        if "any_flag" in matcher and not any(
            flagged(t, f) for t in args for f in matcher["any_flag"]
        ):
            return False
        prefixes = matcher.get("any_prefix")
        return not prefixes or any(t.startswith(p) for t in args for p in prefixes)

    def replaced(self, argv):
        """Yield (key, pattern) for every pattern argv matches, in registry order; the
        first whose context (`loop`, `with`) holds is the one that applies."""
        for name, waiter in self.waiters.items():
            for i, pattern in enumerate(waiter["replaces"]):
                if not self._accepts(pattern, argv):
                    continue
                if any(flagged(t, f) for t in argv[1:] for f in pattern.get("unless_flag", ())):
                    continue
                yield f"{name}:{i}", pattern

    def in_group(self, group, argv):
        """Whether argv runs one of the commands of a `waiting` group such as pid_waits."""
        return any(self._accepts(matcher, argv) for matcher in self.waiting.get(group) or ())

    def probe(self, argv):
        """Return the index of the first probe argv runs, else None."""
        joined = " ".join(argv)
        for i, probe in enumerate(self.waiting["probes"]):
            if self._matches(probe["command"], argv) and (
                "match" not in probe or re.search(probe["match"], joined)
            ):
                return i
        return None

    def suggestion(self, index, argv):
        """The probe's `suggest` filled from argv -- `{1}` the second word after the command,
        `{name}` a group of its `match` -- with gh's -R kept; None when a field is missing
        or the first word is not one of its `verbs`."""
        probe = self.waiting["probes"][index]
        if "suggest" not in probe:
            return None
        options = frozenset(self.waiting.get("value_options", {}).get(argv[0], ()))
        words = positionals(argv, options)[len(probe["command"]) - 1 :]
        found = re.search(probe.get("match", ""), " ".join(argv))
        groups = {k: v for k, v in (found.groupdict() if found else {}).items() if v}
        if words[:1] and probe.get("verbs") and words[0] not in probe["verbs"]:
            return None
        fields = {**{str(i): w for i, w in enumerate(words)}, **groups}
        if any(name not in fields for name in FIELD.findall(probe["suggest"])):
            return None
        text = FIELD.sub(lambda m: fields[m.group(1)], probe["suggest"])
        for i, token in enumerate(argv[:-1]):
            if token in ("-R", "--repo"):
                text += f" -R {argv[i + 1]}"
        return text

    def watcher(self, argv):
        """(is a waiter, is a listed exception such as `agent-wait list`, waits on others)."""
        watchers = self.waiting["watchers"]
        name = os.path.basename(argv[0]) if argv else ""
        if name not in watchers["commands"]:
            return False, False, False
        skipped = bool(set(argv[1:2]) & set(watchers["except"]) or "--help" in argv)
        waits = any(self._matches(words, argv) for words in watchers["waits"])
        return True, skipped, waits or self.in_group("pid_waits", argv)

    def state_changing(self, argv):
        """Return the state-changing command words argv runs, else None."""
        for words in self.waiting["state_changing"]:
            if self._matches(words, argv):
                return words
        return None

    def advice(self, name, concrete=None):
        waiter = self.waiters[name]
        use = f"`{concrete}` (`{waiter['usage']}`)" if concrete else f"`{waiter['usage']}`"
        return (
            f"Use {use} instead, {BACKGROUND}: it waits for {waiter['waits_for']}, "
            "bounded, one watcher per target, and its exit code says how it ended."
        )

    def message(self, key):
        """The deny text for a waiter-pattern, poll or sleep key, naming the replacement."""
        kind, _, rest = key.partition(":")
        if kind in ("poll", "sleep"):
            index, _, concrete = rest.partition("=")
            probe = self.waiting["probes"][int(index)]
            words = " ".join(probe["command"])
            lead = (
                f"Polling `{words}` in a loop hand-rolls a wait on external state."
                if kind == "poll"
                else f"A fixed `sleep` followed by `{words}` hand-rolls a wait: the sleep is "
                "either too short or wasted, and nothing reports the outcome."
            )
            why = f" {probe['why']}" if probe.get("why") else ""
            return f"{lead}{why} {self.advice(probe['waiter'], concrete or None)}"
        pattern = self.waiters[kind]["replaces"][int(rest)]
        return f"{pattern['why']} {self.advice(kind)}"

    def table(self):
        """(name, usage, waits_for, replaced) per waiter, for the directives."""
        rows = []
        for name, waiter in self.waiters.items():
            replaced = [p["what"] for p in waiter["replaces"]]
            probes = [
                p.get("what") or f"`{' '.join(p['command'])}`"
                for p in self.waiting["probes"]
                if p["waiter"] == name
            ]
            if probes:
                replaced.append("sleeping or looping on " + ", ".join(probes))
            rows.append((name, waiter["usage"], waiter["waits_for"], "; ".join(replaced)))
        return rows


@functools.lru_cache(maxsize=4)
def _load(path):
    with open(path, encoding="utf-8") as handle:
        return Registry(json.load(handle))


def load(path=None):
    """The Registry in path, else in policy_path()."""
    return _load(str(path or policy_path()))
