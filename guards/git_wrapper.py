#!/usr/bin/python3
"""git wrapper, installed ahead of the real git on PATH, judging the argv the shell has
already expanded. It refuses a command git would run with core.hooksPath pointing away
from the agent-guards hooks, a config write or alias that would skip them, and
--no-verify; otherwise it execs the real git with the argv unchanged."""

import functools
import os
import subprocess
import sys

REAL_GIT = "/usr/bin/git"
# Repos under here are throwaway (test fixtures): they may run without the system config.
THROWAWAY = "/tmp"
# Global options that change which repo or config the command sees, taking a value.
CONTEXT_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--config-env", "--namespace"})
OTHER_VALUE = frozenset({"--exec-path", "--super-prefix", "--attr-source", "--list-cmds"})
MAX_ALIASES = 8
LAUNDER_REFS = ("refs/remotes/", "refs/tags/")
TAG_VALUE_OPTS = frozenset(
    "-m --message -F --file -u --local-user --cleanup --sort --contains --no-contains "
    "--points-at --merged --no-merged --format --trailer".split()
)
TAG_NOT_CREATING = frozenset("-d --delete -l --list -v --verify".split())
MISSING = object()
HOOKS_PATH_KEY = "core.hookspath"
# Subcommands judged on their arguments; anything else needs only the hooks path check.
JUDGED = frozenset(
    "commit merge am cherry-pick revert rebase push pull config update-ref tag".split()
)
FIX = "Fix the problem the hook reports instead; the hooks are managed by the container."


@functools.cache
def shared():
    """The shared parsing module, imported only for a command that needs it."""
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import commits  # pylint: disable=import-outside-toplevel

    return commits


def split_globals(args):
    """Return (the context options to repeat in a config query, index of the subcommand)."""
    context, i = [], 0
    while i < len(args) and args[i].startswith("-"):
        token = args[i]
        name, eq, _ = token.partition("=")
        if token in CONTEXT_VALUE or (token in OTHER_VALUE and token != "--exec-path"):
            if token in CONTEXT_VALUE:
                context += args[i : i + 2]
            i += 2
            continue
        if (eq and name in CONTEXT_VALUE) or token == "--bare":
            context.append(token)
        i += 1
    return context, i


def real_git(context, *args):
    """Run the real git with the context options; return the CompletedProcess (text)."""
    return subprocess.run(
        [REAL_GIT, *context, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="surrogateescape",
        check=False,
    )


def configured(context, sub):
    """Return {key: value} for core.hooksPath and alias.<sub> as the command would see them
    (None for a key set without a value), or None when git cannot read its config."""
    keys = [r"core\.hookspath"]
    if sub and sub.replace("-", "").isalnum():
        keys.append(r"alias\." + sub.lower())
    proc = real_git(context, "config", "-z", "--get-regexp", "^(" + "|".join(keys) + ")$")
    if proc.returncode not in (0, 1):
        return None
    found = {}
    for record in proc.stdout.split("\0"):
        if record:
            key, sep, value = record.partition("\n")
            found[key] = value if sep else None
    return found


def same_path(value, hooks):
    return os.path.realpath(os.path.expanduser(value)) == os.path.realpath(hooks)


def throwaway(context):
    """True outside a repo, or in one whose git directory is under THROWAWAY."""
    proc = real_git(context, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if proc.returncode:
        return True
    return shared().contains(THROWAWAY, proc.stdout.strip())


def hooks_refusal(context, found, hooks):
    """Return why the command must not run with the effective core.hooksPath, else None."""
    value = found.get(HOOKS_PATH_KEY, MISSING)
    if value is MISSING:
        if throwaway(context):
            return None
        return (
            f"core.hooksPath is not set, so the commit hooks in {hooks} would not run: "
            "the system git config is being bypassed (GIT_CONFIG_NOSYSTEM, "
            f"GIT_CONFIG_SYSTEM). Unset that variable. {FIX}"
        )
    if value is not None and same_path(value, hooks):
        return None
    origin = real_git(context, "config", "--show-scope", "--show-origin", "--get", "core.hooksPath")
    where = origin.stdout.strip().rsplit("\t", 1)[0].replace("\t", " ") or "unknown origin"
    return (
        f"core.hooksPath is {value!r} ({where}), not {hooks}, so the commit hooks would "
        "not run. Remove that setting (`git config --<scope> --unset core.hooksPath`, or "
        f"drop the -c/--config-env/GIT_CONFIG_* override), then retry. {FIX}"
    )


def expand(context, sub, args, found):
    """Resolve sub through git aliases: return (subcommand, args, shell text or None).
    A command git implements itself is never an alias, so aliases of the commands
    checked here are ignored, as git ignores them."""
    for _ in range(MAX_ALIASES):
        if sub is None or sub in JUDGED:
            break
        value = found.get(f"alias.{sub.lower()}")
        if value is None:
            break
        if value.startswith("!"):
            return sub, args, value[1:]
        try:
            words = shared().shlex.split(value)
        except ValueError:
            break
        if not words:
            break
        sub, args = words[0], words[1:] + args
        found = configured(context, sub) or {}
    return sub, args, None


def shell_refusal(text):
    """Return why a shell alias must not run, else None: shell aliases run the real git."""
    lowered = text.lower()
    if "hookspath" in lowered or "git_config" in lowered or "--no-veri" in lowered:
        return f"the shell alias `!{text}` would skip or replace the commit hooks. {FIX}"
    for segment in shared().segments(text):
        found = shared().git_invocation(segment, None)
        if found and shared().verify_skip(found[1][0] if found[1] else None, found[1][1:]):
            return f"the shell alias `!{text}` skips the commit hooks. {FIX}"
    return None


def alias_refusal(value):
    """Return why an alias with this definition must not be written, else None."""
    if value.startswith("!"):
        return (
            f"shell aliases (`!{value[1:]}`) run git without this wrapper's checks; "
            "write a script instead"
        )
    if "hookspath" in value.lower():
        return f"the alias `{value}` would change core.hooksPath"
    try:
        words = shared().shlex.split(value)
    except ValueError:
        return None
    if words and shared().verify_skip(words[0], words[1:]):
        return f"the alias `{value}` skips the commit hooks"
    return None


def include_target(context, change):
    """Return the absolute path an include.path value names, relative to the file it is in."""
    path = os.path.expanduser(change.value)
    if os.path.isabs(path):
        return path
    if change.scope == "--file":
        base = os.path.dirname(os.path.abspath(change.file))
    elif change.scope == "--global":
        base = os.path.expanduser("~")
    elif change.scope == "--system":
        base = "/etc"
    else:
        flag = "--absolute-git-dir" if change.scope == "--worktree" else "--git-common-dir"
        proc = real_git(context, "rev-parse", "--path-format=absolute", flag)
        base = proc.stdout.strip() or os.getcwd()
    return os.path.join(base, path)


def hooks_path_write_refusal(change, hooks):
    """Return why a write of core.hooksPath must not run: only unsetting it below the
    system scope, which restores the system value, or setting it to hooks may."""
    if change.kind == "set" and not same_path(change.value or "", hooks):
        return f"setting core.hooksPath to {change.value!r} would skip the commit hooks. {FIX}"
    if change.kind == "unset" and change.scope == "--system":
        return f"unsetting the system core.hooksPath would skip the commit hooks. {FIX}"
    return None


def include_refusal(context, change):
    """Return why an include.path write must not run: the file it names sets hooksPath."""
    target = include_target(context, change)
    proc = real_git(context, "config", "--file", target, "--includes", "--get-regexp", "hookspath")
    if proc.returncode == 0:
        return f"{target}, included by {change.key}, sets core.hooksPath. {FIX}"
    return None


def config_refusal(context, args, hooks):
    """Return why a `git config` write must not run, else None."""
    change = shared().config_change(args)
    if change is None or change.kind == "other":
        return None
    key = shared().config_key(change.key)
    if key == HOOKS_PATH_KEY:
        return hooks_path_write_refusal(change, hooks)
    if change.kind != "set" or change.value is None:
        return None
    if key.startswith("alias."):
        found = alias_refusal(change.value)
        return f"refusing alias.{key[6:]}: {found}. {FIX}" if found else None
    if key == "include.path" or (key.startswith("includeif.") and key.endswith(".path")):
        return include_refusal(context, change)
    return None


def positionals(sub, args):
    """Return the positional arguments of update-ref or tag, or None when the command
    deletes, lists or verifies rather than creating a ref."""
    found, j = [], 0
    while j < len(args):
        token, j = args[j], j + 1
        if token in (TAG_NOT_CREATING if sub == "tag" else ("-d", "--delete", "--stdin")):
            return None
        if token.startswith("-"):
            j += token in (TAG_VALUE_OPTS if sub == "tag" else ("-m",))
        else:
            found.append(token)
    return found


def launder_refusal(context, sub, args):
    """Return why the command must not plant a commit outside the branches, else None:
    the reference-transaction hook trusts commits reachable from tags and remote refs."""
    found = positionals(sub, args) or []
    if sub == "update-ref":
        if found and found[0].startswith(LAUNDER_REFS):
            return (
                f"update-ref of {found[0]} would let its commits skip the "
                "reference-transaction check; use git fetch or git tag. " + FIX
            )
        return None
    if len(found) < 2:
        return None
    proc = real_git(context, "rev-list", "-n1", found[1], "--not", "--exclude=refs/stash", "--all")
    if proc.returncode or not proc.stdout.strip():
        return None
    return (
        f"tagging {found[1]}, a commit no branch holds, would let it skip the "
        "reference-transaction check. Commit it on a branch first. " + FIX
    )


def command_refusal(context, sub, args, hooks):
    """Return why `git sub args`, aliases resolved, must not run, else None."""
    if sub == "config":
        return config_refusal(context, args, hooks)
    if sub in ("update-ref", "tag"):
        return launder_refusal(context, sub, args)
    flag = shared().verify_skip(sub, args)
    if not flag:
        return None
    return (
        f"`git {sub} {flag}` would skip the commit hooks; the reference-transaction "
        f"hook checks the commits regardless. {FIX}"
    )


def refusal(hooks, args):
    """Return why `git args` must not run, else None."""
    context, i = split_globals(args)
    sub, rest = (args[i], args[i + 1 :]) if i < len(args) else (None, [])
    found = configured(context, sub)
    if found is None:
        return None
    reason = None if sub == "config" else hooks_refusal(context, found, hooks)
    if reason:
        return reason
    sub, rest, shell = expand(context, sub, rest, found)
    if shell is not None:
        return shell_refusal(shell)
    return command_refusal(context, sub, rest, hooks) if sub in JUDGED else None


def main(argv=None):
    """argv: the agent-guards hooks directory, then git's arguments."""
    argv = sys.argv[1:] if argv is None else argv
    hooks, args = argv[0], argv[1:]
    reason = refusal(hooks, args)
    if reason:
        print(f"agent-guards git: refused: {reason}", file=sys.stderr)
        return 1
    os.execv(REAL_GIT, ["git", *args])
    return 0


if __name__ == "__main__":
    sys.exit(main())
