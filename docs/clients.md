# Clients

The image `ghcr.io/anarkiwi/agent-guards:<version>` carries the guards,
`agent-wait`, `pr-wait`, the waiter registry, each client's hook configuration
and each client's directives at
the absolute paths the clients install them at. Each client Dockerfile names
it in a `FROM` line, so dependabot's docker ecosystem raises the version in
every client the way it raises a base image.

## Client pin updates

Each client runs Dependabot for Docker images. On a successful client CI
run the trusted default branch invokes `agent-wait pr NUMBER --merge
--guard-update SHA` with the tested commit. The waiter verifies the PR
author, client repository, target branch, single Dockerfile edit and latest
published agent-guards release before merging. Other changes stay manual.
The job needs read access to checks and statuses and write access to the
client's contents and pull requests. It never checks out the proposed code.

## policy.json

The one statement of which guard runs on which event. `events.PreToolUse` is a
list of groups, each naming an abstract tool class and the guards to run, in
order, for any tool of that class; `events.SessionStart` groups carry their
own `matcher` and an optional `timeout` in seconds. `clients` maps each class
to each client's tool names:

| Class | claude (`matcher` regex) | codex (`matcher` regex) | opencode (tool ids) |
| --- | --- | --- | --- |
| `shell` | `Bash` | `Bash` | `bash` |
| `write` | `Write\|Edit\|MultiEdit\|NotebookEdit` | `apply_patch` | `write`, `edit` |

Adding a guard is one edit here; every client picks it up from the next image.
`render.py` refuses a policy that names a guard missing from `guards/`, a
class outside `shell`/`write`, or a client that does not map both classes.

## Required builder

[`build_guard.py`](guards.md#build_guardpy) reads two variables from the
session's environment:

| Variable | Set by | Value |
| --- | --- | --- |
| `AGENT_BUILDER_NAME` | `fleet/builder.py`, with the builder's definition (see [Remote builder](fleet.md#remote-builder)) | the buildx builder every image build must select; unset or empty, the guard does nothing |
| `AGENT_BUILD_REGISTRY` | the launcher or host, where a site wants it | optional `host[:port]`, such as `registry.example:5000`: every build must push its result under it |

A launcher that also sets `BUILDX_BUILDER` to the same name selects the builder
for every build in the session; without it each build command names the builder.

## Waiter registry

The `waiters` and `waiting` sections of `policy.json` are the one statement of
how a session waits: `agent-wait` implements one subcommand per waiter,
`wait_guard.py` denies what each replaces, and the directives' "waiting and
verifying" table is rendered from them. `render.py` refuses a malformed
registry (`guards/waiters.py` `check()`).

Each `waiters[]` entry:

| Key | Meaning |
| --- | --- |
| `name` | the `agent-wait` subcommand, `[a-z][a-z0-9-]*`, unique |
| `usage` | the invocation named in denials and the directives; starts `agent-wait <name>` |
| `waits_for` | what it waits for, as a phrase |
| `exits` | `{"<code>": "<outcome>"}`, `0` included; must equal the codes `agent-wait` returns |
| `replaces` | hand-rolled patterns it replaces: `command` (the command and its leading positional words), optional `any_flag` (one must be present), `unless_flag` (none may be), `loop` (`any`: only inside a loop; `polling`: only inside a polling loop; absent: anywhere), `with` (a `waiting` group, `pid_waits`, that the same call must also run), `what` (for the table) and `why` (for the denial) |

`waiting` holds what is not one waiter's:

| Key | Meaning |
| --- | --- |
| `sleep_seconds` | the shortest fixed `sleep` that, followed by a probe, is a hand-rolled wait |
| `probes` | `{command, match?, waiter, what?, verbs?, suggest?, why?}`: commands that check external state; polled in a loop or run after such a sleep, they are denied naming `waiter`. The first probe whose `command` matches and whose `match` regex (if any) is found in the joined command wins; a probe with `match` needs a `what`, a runnable example shown in the table and used by the tests. `suggest` (starting `agent-wait <waiter>`) is filled from the command -- `{1}` the second word after the probe's command words, `{name}` a named group of `match` -- when its first word is one of `verbs`, and a `-R` is carried over |
| `pid_waits` | `{command, any_flag?, any_prefix?}`: commands that wait on a PID (`tail --pid`, `waitpid`, `wait`, `kill -0`, `agent-wait pid`, `test`/`[`/`ls`/`stat` of `/proc/...`) |
| `watchers` | `commands` (the waiters' names), `except` (first arguments that do not wait: `list`, `stop`, `-h`, `--help`), `waits` (waiter commands that wait around another command: `agent-wait cmd`) and `why`, the denial of a wait on a waiter |
| `state_changing` | commands whose exit code a pipe into a filter would hide |
| `filters` | the commands that hide it (`head`, `tail`, `grep`, `sed`, `awk`) |
| `value_options` | per command, the options that take a value, so matching skips it |

Adding a waiter is one `waiters[]` entry (plus any `probes` naming it) and one
`wait_<name>` function in `tools/agent_wait.py`'s `SUBCOMMANDS`; the guard,
the directives and the generated tests (`guards/test_wait_guard.py` turns every
pattern into a denial case and every usage into an allowed background call)
follow from the registry.

## Rendered layout

`render/render.py OUT` writes this tree under `OUT` (the image's final stage
is exactly that tree on `scratch`):

| Path | Mode | Content |
| --- | --- | --- |
| `/usr/local/lib/agent-guards/<name>.py` | 0755 | every `guards/*.py` except tests, `conftest.py` and `hooktest.py`, so a shared module such as `commits.py` sits on the guards' `sys.path`; includes `pre_commit.py` |
| `/usr/local/lib/agent-guards/git-hooks/commit-msg` | 0755 | shim running `commit_msg.py` on the proposed commit message |
| `/usr/local/lib/agent-guards/git-hooks/pre-commit` | 0755 | shim running `/usr/bin/python3 /usr/local/lib/agent-guards/pre_commit.py "$@"`, in the directory `core.hooksPath` names |
| `/usr/local/lib/agent-guards/git-hooks/pre-merge-commit` | 0755 | the same shim for `pre_merge_commit.py` |
| `/usr/local/lib/agent-guards/git-hooks/pre-push` | 0755 | the same shim for `pre_push.py` |
| `/usr/local/lib/agent-guards/git-hooks/reference-transaction` | 0755 | the same shim for `ref_transaction.py` |
| `/usr/local/lib/agent-guards/git-wrapper` | 0755 | shim running `/usr/bin/python3 -I -S /usr/local/lib/agent-guards/git_wrapper.py /usr/local/lib/agent-guards/git-hooks "$@"`; clients link `/usr/local/bin/git` to it |
| `/usr/local/lib/agent-guards/agent_wait.py`, `gh_kinds.py`, `watch_core.py`, `pr_wait.py` | 0755 | `tools/`, beside the guards whose modules (`waiters`, `worktree_prune`, `commits`) `agent_wait.py` imports |
| `/usr/local/lib/agent-guards/policy.json` | 0644 | `policy.json`, the waiter registry `waiters.py` reads from beside itself |
| `/usr/local/bin/agent-wait` | 0755 | shim running `/usr/bin/python3 /usr/local/lib/agent-guards/agent_wait.py "$@"` |
| `/usr/local/bin/pr-wait` | 0755 | shim running `/usr/bin/python3 /usr/local/lib/agent-guards/pr_wait.py "$@"` |
| `/usr/local/lib/agent-guards/fleet/known_hosts.py` | 0755 | `fleet/known_hosts.py`, run by each client's `run.sh` in its built image (see [fleet.md](fleet.md)) |
| `/usr/local/share/agent-guards/claude/hooks.json` | 0644 | `{"hooks": ...}` for Claude Code's `settings.json` |
| `/usr/local/share/agent-guards/claude/CLAUDE.md` | 0644 | directives |
| `/usr/local/share/agent-guards/codex/hooks.json` | 0644 | Codex `hooks.json` |
| `/usr/local/share/agent-guards/codex/AGENTS.md` | 0644 | directives |
| `/usr/local/share/agent-guards/opencode/guards.js` | 0644 | the opencode plugin (`adapters/opencode/`) |
| `/usr/local/share/agent-guards/opencode/policy.json` | 0644 | `policy.json`, read by the plugin from beside itself |
| `/usr/local/share/agent-guards/opencode/AGENTS.md` | 0644 | directives |

Hook commands are the absolute guard paths. Modules no policy group names,
such as `commits.py` and `pre_commit.py`, install all the same. Guards run on `/usr/bin/python3`
by shebang, so a client image needs `python3`, `python3-pygments`,
`python3-yaml`, `python3-packaging`, `black` and `clang-format` from apt, plus
`git` and `gh`. Rust work requires `cargo`, `rustfmt` and `clippy` on PATH.
`ci_versions.py` reads a repo's workflows with PyYAML and
compares versions with `packaging`; without either, a black or pylint run, or
a Python commit, in a repo that has workflows is denied with the install
command. `agent-wait` uses PyYAML only to read a workflow's `timeout-minutes`
for stall detection; without it every job gets GitHub's 360-minute default.

## Directives

`directives/AGENTS.md.j2` is one Jinja2 template rendered with `client` set to
`claude`, `codex` or `opencode`. The text is shared except for:

- the header naming the installed file (codex: `~/.codex/AGENTS.md`, project
  `AGENTS.md` files),
- the client name used for commit and pull request attribution, which project
  instructions cannot override,
- the docker socket sentence: claude and codex describe the bind-filtering
  proxy, opencode the plain socket,
- how waiters are started: `run_in_background` for claude, in the background
  otherwise.

The "waiting and verifying" section's table and filter list are rendered from
the [waiter registry](#waiter-registry).

Edit the directives here, never in a client repo. `render/test_render.py`
pins the claude render byte for byte to `render/fixtures/CLAUDE.md` and the claude hooks to
`render/fixtures/claude-settings-hooks.json`.

## opencode adapter

opencode has no command-hook protocol, so `adapters/opencode/guards.js`, an
opencode plugin, supplies one. At startup it runs the `SessionStart` groups
whose matcher accepts `startup`; before each tool call it builds the Claude
Code payload (`bash` as `Bash`, `write` as `Write`, `edit` as `Edit`) and runs
that tool's guards concurrently, with `AGENT_GUARDS_POLICY` set to the policy it
loaded so `wait_guard.py` reads the same waiter registry. Any denial, or a
guard that fails to run, throws, so opencode records the reason as the call's
error.

| Variable | Default |
| --- | --- |
| `AGENT_GUARDS_DIR` (or `OPENAGENT_GUARDS`) | `/usr/local/lib/agent-guards` |
| `AGENT_GUARDS_PYTHON` (or `OPENAGENT_GUARD_PYTHON`) | `/usr/bin/python3` |
| `AGENT_GUARDS_POLICY` | `policy.json` beside `guards.js` |

opencode calls every export of a plugin file as a plugin, so `guards.js`
exports only `Guards`.

## Consuming the image

From 0.7.0 to 0.10.0 a client changes only its `FROM` line: the new modules
sit in `/usr/local/lib/agent-guards/`, which every client copies whole, and
`/usr/local/bin/pr-wait` keeps its path. 0.10.0 also needs
`python3-packaging` and `python3-yaml` beside `python3-pygments` in the
client's apt install; openagent's image lacks `python3-yaml`.

Each client adds the `FROM` line before its own stages and copies what it
needs. Pin the version; dependabot bumps it. Every client enables
[commit enforcement](guards.md#commit-enforcement) with these lines, run as
root after the `COPY` of `/usr/local/lib/agent-guards/`: the system
`core.hooksPath` names the hooks, and the git wrapper goes ahead of
`/usr/bin/git` on `PATH`:

    RUN git config --system core.hooksPath /usr/local/lib/agent-guards/git-hooks \
        && ln -sf /usr/local/lib/agent-guards/git-wrapper /usr/local/bin/git \
        && python3 -m compileall -q /usr/local/lib/agent-guards

`/usr/local/bin` precedes `/usr/bin` on the default `PATH` of every client
image; the wrapper execs `/usr/bin/git`, so the image's git package must stay
at that path. `compileall` writes the bytecode the unprivileged user cannot, so
the wrapper and hooks, which run on every git command and ref update, do not
recompile their modules each time. `render/client-e2e.sh CLIENT_IMAGE
GUARDS_IMAGE` installs a guards image into a client image with these lines and
checks that the wrapper and hooks stop an unformatted `git commit -n` and a
`core.hooksPath` override.

### claude

    FROM ghcr.io/anarkiwi/agent-guards:0.10.0 AS guards
    ...
    COPY --from=guards /usr/local/lib/agent-guards/ /usr/local/lib/agent-guards/
    COPY --from=guards /usr/local/bin/pr-wait /usr/local/bin/agent-wait /usr/local/bin/
    COPY --from=guards /usr/local/share/agent-guards/claude/ /usr/local/share/agent-guards/claude/
    RUN git config --system core.hooksPath /usr/local/lib/agent-guards/git-hooks \
        && ln -sf /usr/local/lib/agent-guards/git-wrapper /usr/local/bin/git \
        && python3 -m compileall -q /usr/local/lib/agent-guards
    COPY --from=guards --chown=${UID}:${GID} \
        /usr/local/share/agent-guards/claude/CLAUDE.md "${HOME_DIR}/.claude/CLAUDE.md"
    COPY settings.json /tmp/settings.json
    RUN jq -s '.[0] * .[1]' /tmp/settings.json \
            /usr/local/share/agent-guards/claude/hooks.json \
            > /usr/local/share/claude-settings.json \
        && rm /tmp/settings.json

The `RUN` runs as root. The repo's `settings.json` then drops its `hooks` key, and `CLAUDE.md` and the
`hooks/` and `tools/` copies are removed from the claude repo.

### codex

    FROM ghcr.io/anarkiwi/agent-guards:0.10.0 AS guards
    ...
    COPY --from=guards /usr/local/lib/agent-guards/ /usr/local/lib/agent-guards/
    COPY --from=guards /usr/local/bin/pr-wait /usr/local/bin/agent-wait /usr/local/bin/
    COPY --from=guards /usr/local/share/agent-guards/codex/hooks.json /etc/codex/hooks.json
    RUN git config --system core.hooksPath /usr/local/lib/agent-guards/git-hooks \
        && ln -sf /usr/local/lib/agent-guards/git-wrapper /usr/local/bin/git \
        && python3 -m compileall -q /usr/local/lib/agent-guards
    COPY --from=guards --chown=${UID}:${GID} \
        /usr/local/share/agent-guards/codex/AGENTS.md "${HOME_DIR}/.codex/AGENTS.md"

`/etc/codex` is Codex's system layer, which it treats as managed, so these hooks
run without the per-user `/hooks` trust review; the hooks feature is on by default.

### opencode

    FROM ghcr.io/anarkiwi/agent-guards:0.10.0 AS guards
    ...
    COPY --from=guards /usr/local/lib/agent-guards/ /usr/local/lib/agent-guards/
    COPY --from=guards /usr/local/bin/pr-wait /usr/local/bin/agent-wait /usr/local/bin/
    RUN git config --system core.hooksPath /usr/local/lib/agent-guards/git-hooks \
        && ln -sf /usr/local/lib/agent-guards/git-wrapper /usr/local/bin/git \
        && python3 -m compileall -q /usr/local/lib/agent-guards
    USER ${CONTAINER_USER}
    COPY --from=guards --chown=${UID}:${GID} \
        /usr/local/share/agent-guards/opencode/AGENTS.md "${HOME_DIR}/.config/opencode/AGENTS.md"
    COPY --from=guards --chown=${UID}:${GID} \
        /usr/local/share/agent-guards/opencode/guards.js \
        /usr/local/share/agent-guards/opencode/policy.json \
        "${HOME_DIR}/.config/opencode/plugins/"

opencode loads `plugins/*.js` and `*.ts` only, so `policy.json` beside the
plugin is read by it and not loaded as a plugin. openagent's `hooks/` copies
of the guards and of `guards.js` are then removed.

## Release

`VERSION` holds the image version. A PR that changes anything shipped bumps
it; on merge, `.github/workflows/release.yml` sees that tag `v<VERSION>` does
not exist yet, builds `linux/amd64` and `linux/arm64`, pushes
`ghcr.io/anarkiwi/agent-guards:<VERSION>` and `:latest`, then creates the tag
and a GitHub release. A merge without a bump publishes nothing. On a pull
request the same workflow builds both platforms without pushing.

CI (`.github/workflows/ci.yml`) also builds the image and checks with
`render/check-image.sh` that it holds exactly the tree `render.py` writes from
the checkout, file for file and mode for mode.

## Test

    cd render && pytest -n auto --dist=worksteal --cov=render --cov-fail-under=85
    cd adapters/opencode && node --test guards.test.js
    docker build -t agent-guards:dev . && render/check-image.sh agent-guards:dev

## Client base images

`Dockerfile.base` supplies Ubuntu tools, Rust, act, device utilities and
`/opt/agent-venv`. Clients activate their writable session environment and
append the image packages through a .pth file. The base includes neither the
guards nor an account. The client pins its guards independently.

Changes to the base recipe or its workflow build and test both architectures
on native runners. A push to main publishes a platform index for each Ubuntu
release. Select its digest from the Client bases workflow summary or inspect it
with `docker buildx imagetools inspect ghcr.io/anarkiwi/agent-guards:base-24.04-<commit>`.
Use the index digest for `AGENT_BASE=ghcr.io/anarkiwi/agent-guards@sha256:<digest>`
on compatible hosts. Leave the override unset for a custom CUDA base.
