#!/usr/bin/python3
"""PreToolUse guard keeping image builds on the builder the launcher handed the session.
Inert unless AGENT_BUILDER_NAME names that builder. Denies a build that does not select
it, and a command that switches, redefines or removes it; where AGENT_BUILD_REGISTRY names
a registry, also a result not pushed there."""

import csv
import os
import shlex
import sys
from collections import namedtuple

import commits

# fleet/builder.py passes the builder's name into the session under this name.
NAME_VAR = "AGENT_BUILDER_NAME"
REGISTRY_VAR = "AGENT_BUILD_REGISTRY"
BUILDER_VAR = "BUILDX_BUILDER"
LEGACY_VAR = "DOCKER_BUILDKIT"
COMPOSE_VALUE_OPTS = frozenset(
    "-f --file -p --project-name --project-directory --profile --env-file --ansi "
    "--progress --parallel".split()
)
BUILD_VERBS = frozenset({"build", "bake"})
BUILDX_VERBS = BUILD_VERBS | {"use", "create", "rm", "stop"}
# compose verbs that build only when given --build.
COMPOSE_OPTIONAL = frozenset({"up", "create"})
BUILDX_GROUP = (frozenset({"--builder"}), BUILDX_VERBS)
# Command group -> (options taking a value before its verb, the verbs judged).
GROUPS = {
    "": (frozenset(), frozenset({"build"})),
    "image": (frozenset(), frozenset({"build"})),
    "builder": BUILDX_GROUP,
    "buildx": BUILDX_GROUP,
    "compose": (COMPOSE_VALUE_OPTS, COMPOSE_OPTIONAL | {"build"}),
}
# Groups whose builds DOCKER_BUILDKIT=0 hands to the daemon's legacy builder.
LEGACY_GROUPS = frozenset(GROUPS) - {"buildx"}
ALIASES = {"b": "build", "f": "bake"}
VALUE_LONG = frozenset({"--builder", "--output", "--tag", "--call", "--set", "--name"})
VALUE_SHORT = {"t": "--tag", "o": "--output"}
BOOL_SHORT = frozenset("qD")
# Output types that leave no image anywhere.
NO_IMAGE = frozenset({"local", "tar", "cacheonly"})

Call = namedtuple("Call", "group verb selected env args text")


def parse(segment, environ):
    """Return Call(group, verb, selected, env, args, text) for a docker build, bake or
    builder command, else None; env is the environment the command runs in."""
    run = commits.running(segment, "docker-compose")
    if run is not None:
        words = ["compose", *run.argv[1:]]
    else:
        call = commits.docker_call(segment)
        if call is None:
            return None
        run, words = call
    group = words[0] if words[:1] and words[0] in GROUPS else ""
    value_opts, verbs = GROUPS[group]
    selected, i = commits.leading_options(words, value_opts, start=int(bool(group)))
    verb = ALIASES.get(words[i], words[i]) if i < len(words) else None
    if verb not in verbs:
        return None
    env = {**environ, **dict(a.partition("=")[::2] for a in run.assignments)}
    chosen = [selected["--builder"]] if "--builder" in selected else []
    unset = [a for a in run.assignments if a.startswith(f"{BUILDER_VAR}=")]
    text = shlex.join(word for word in segment if word not in unset)
    return Call(group, verb, chosen, env, words[i + 1 :], text)


def flags(args):
    """Yield (option, value) per option and ("", word) per other word of a build's
    arguments; value is None unless the option is written `--name=value` or takes one."""
    j = 0
    while j < len(args):
        token, j = args[j], j + 1
        if token == "--":
            return
        if not token.startswith("-") or token == "-":
            yield "", token
        elif token.startswith("--"):
            name, eq, value = token.partition("=")
            if not eq and name in VALUE_LONG:
                value, j = (args[j] if j < len(args) else ""), j + 1
            yield name, value if eq or name in VALUE_LONG else None
        else:
            for k, char in enumerate(token[1:], 1):
                if char in VALUE_SHORT:
                    value = token[k + 1 :]
                    if not value:
                        value, j = (args[j] if j < len(args) else ""), j + 1
                    yield VALUE_SHORT[char], value
                if char not in BOOL_SHORT:
                    break


def expand(value, env):
    """Return value with a `$NAME` or `${NAME}` of the two launcher variables replaced."""
    for name in (NAME_VAR, REGISTRY_VAR):
        if name in env:
            value = value.replace(f"${{{name}}}", env[name]).replace(f"${name}", env[name])
    return value


def output(spec):
    """Return (type, fields) of an `--output` value; a bare path is a local directory."""
    if "=" not in spec:
        return "local", {}
    fields = dict(part.partition("=")[::2] for part in next(csv.reader([spec]), []))
    return fields.get("type", "local"), fields


def known(value):
    """Return whether value is text the guard can judge: set and free of shell expansion."""
    return bool(value) and not commits.unresolvable(value)


def placed(opts, on, registry):
    """Yield why a build's result is not an image pushed under registry."""
    if on & {"--check", "--print"} or any(n == "--call" and v != "build" for n, v in opts):
        return
    sets = [value.partition("=")[::2] for name, value in opts if name == "--set"]
    specs = [value for name, value in opts if name == "--output"]
    specs += [value for key, value in sets if key.endswith(".output")]
    tags = [value for name, value in opts if name == "--tag"]
    tags += [value for key, value in sets if key.endswith(".tags")]
    if "--load" in on:
        yield "`--load` leaves the image only in a local daemon"
    elif "--push" not in on and not specs:
        yield "no `--push`: the image would reach no registry"
    for spec in filter(known, specs):
        kind, fields = output(spec)
        if kind == "registry" or (kind == "image" and fields.get("push") == "true"):
            tags += fields.get("name", "").split(",")
        elif kind not in NO_IMAGE:
            yield f"`--output {spec}` pushes no image"
    for tag in filter(known, tags):
        if not tag.startswith(f"{registry}/"):
            yield f"tag `{tag}` is not under `{registry}/`"


def managed(verb, opts, chosen, builder):
    """Yield why a `docker buildx use|create|rm|stop` changes the builder builds use."""
    if verb == "use":
        yield "`docker buildx use` switches the current builder"
    elif verb == "create":
        if any(name == "--use" and value != "false" for name, value in opts):
            yield "`docker buildx create --use` switches the current builder"
        if ("--name", builder) in opts:
            yield f"`docker buildx create` redefines the required builder `{builder}`"
    else:
        names = [value for name, value in opts if not name]
        if builder in (names or chosen or [builder]):
            yield f"`docker buildx {verb}` takes the required builder `{builder}` away"


def routed(call, chosen, builder):
    """Yield why a build would not run on builder: buildx takes the last `--builder`,
    else BUILDX_BUILDER, else the current builder of the session's own daemon."""
    name = chosen[-1] if chosen else expand(call.env.get(BUILDER_VAR, ""), call.env)
    if not name:
        yield (
            f"`{call.text}` selects no builder, so it builds on the session's own "
            f"Docker daemon: run `{BUILDER_VAR}={builder} {call.text}`"
        )
    elif name != builder:
        yield f"builder `{name}` is not the required builder `{builder}`"
    if call.group in LEGACY_GROUPS and call.env.get(LEGACY_VAR) == "0":
        yield f"`{LEGACY_VAR}=0` builds with the daemon's legacy builder, not buildx"


def judge(call, builder, registry):
    """Yield why a parsed call breaks the required-builder rule."""
    opts = [(name, value and expand(value, call.env)) for name, value in flags(call.args)]
    on = {name for name, value in opts if value != "false"}
    chosen = [expand(name, call.env) for name in call.selected]
    chosen += [value for name, value in opts if name == "--builder"]
    if call.group != "compose" and call.verb not in BUILD_VERBS:
        yield from managed(call.verb, opts, chosen, builder)
        return
    if "--help" in on or (call.verb in COMPOSE_OPTIONAL and "--build" not in on):
        return
    if not ("--print" in on and (call.verb == "bake" or call.group == "compose")):
        yield from routed(call, chosen, builder)
    if registry:
        yield from placed(opts, on, registry)


def site(environ):
    """Return (required builder, registry) as the launcher set them, "" where unset."""
    return environ.get(NAME_VAR, "").strip(), environ.get(REGISTRY_VAR, "").strip().strip("/")


def violations(event, environ):
    """Yield each reason a command in the payload breaks the rule; nothing unless
    environ names a builder."""
    builder, registry = site(environ)
    if not builder:
        return
    for _, segment in commits.commands(event):
        call = parse(segment, environ)
        if call is not None:
            yield from judge(call, builder, registry)


def explain(found, environ):
    builder, registry = site(environ)
    lines = "\n".join(f"  {line}" for line in found)
    text = (
        f"Blocked: this session's image builds run on the buildx builder `{builder}` "
        f"(`${NAME_VAR}`), never on a host's own Docker daemon:\n{lines}\n"
        f"Select it on every build: `docker buildx build --builder {builder} ...` (also "
        "`docker build`, `docker buildx bake`, `docker compose build`), or a "
        f"`{BUILDER_VAR}={builder}` prefix, the only form `docker compose up --build` takes."
    )
    if registry:
        text += (
            f" Push the result under `${REGISTRY_VAR}`: `-t {registry}/<name>:<tag> --push`, "
            "then `docker pull` it where it runs."
        )
    return text


def main():
    found = list(dict.fromkeys(violations(commits.payload(), os.environ)))
    return commits.deny_found(found, lambda lines: explain(lines, os.environ))


if __name__ == "__main__":
    sys.exit(main())
