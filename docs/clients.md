# Clients

The image `ghcr.io/anarkiwi/agent-guards:<version>` carries the guards,
`pr-wait`, each client's hook configuration and each client's directives at
the absolute paths the clients install them at. Each client Dockerfile names
it in a `FROM` line, so dependabot's docker ecosystem raises the version in
every client the way it raises a base image.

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

## Rendered layout

`render/render.py OUT` writes this tree under `OUT` (the image's final stage
is exactly that tree on `scratch`):

| Path | Mode | Content |
| --- | --- | --- |
| `/usr/local/lib/agent-guards/<name>.py` | 0755 | every `guards/*.py` except tests, `conftest.py` and `hooktest.py`, so a shared module such as `commits.py` sits on the guards' `sys.path`; includes `pre_commit.py` |
| `/usr/local/lib/agent-guards/git-hooks/pre-commit` | 0755 | shim running `/usr/bin/python3 /usr/local/lib/agent-guards/pre_commit.py "$@"`, in the directory `core.hooksPath` names |
| `/usr/local/bin/pr-wait` | 0755 | `tools/pr_wait.py` |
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
by shebang, so a client image needs `python3`, `python3-pygments`, `black` and
`clang-format` from apt, plus `git` and `gh`.

## Directives

`directives/AGENTS.md.j2` is one Jinja2 template rendered with `client` set to
`claude`, `codex` or `opencode`. The text is shared except for:

- the header naming the installed file (codex: `~/.codex/AGENTS.md`, project
  `AGENTS.md` files),
- the docker socket sentence: claude and codex describe the bind-filtering
  proxy, opencode the plain socket,
- how `pr-wait` is started: `run_in_background` for claude, in the background
  otherwise.

Edit the directives here, never in a client repo. `render/test_render.py`
pins the claude render byte for byte to `render/fixtures/CLAUDE.md` and the claude hooks to
`render/fixtures/claude-settings-hooks.json`.

## opencode adapter

opencode has no command-hook protocol, so `adapters/opencode/guards.js`, an
opencode plugin, supplies one. At startup it runs the `SessionStart` groups
whose matcher accepts `startup`; before each tool call it builds the Claude
Code payload (`bash` as `Bash`, `write` as `Write`, `edit` as `Edit`) and runs
that tool's guards concurrently. Any denial, or a guard that fails to run,
throws, so opencode records the reason as the call's error.

| Variable | Default |
| --- | --- |
| `AGENT_GUARDS_DIR` (or `OPENAGENT_GUARDS`) | `/usr/local/lib/agent-guards` |
| `AGENT_GUARDS_PYTHON` (or `OPENAGENT_GUARD_PYTHON`) | `/usr/bin/python3` |
| `AGENT_GUARDS_POLICY` | `policy.json` beside `guards.js` |

opencode calls every export of a plugin file as a plugin, so `guards.js`
exports only `Guards`.

## Consuming the image

Each client adds the `FROM` line before its own stages and copies what it
needs. Pin the version; dependabot bumps it. Every client enables the
[commit hook](guards.md#commit-hook) with this line, run as root after the
`COPY` of `/usr/local/lib/agent-guards/`:

    RUN git config --system core.hooksPath /usr/local/lib/agent-guards/git-hooks

### claude

    FROM ghcr.io/anarkiwi/agent-guards:0.5.0 AS guards
    ...
    COPY --from=guards /usr/local/lib/agent-guards/ /usr/local/lib/agent-guards/
    COPY --from=guards /usr/local/bin/pr-wait /usr/local/bin/pr-wait
    COPY --from=guards /usr/local/share/agent-guards/claude/ /usr/local/share/agent-guards/claude/
    RUN git config --system core.hooksPath /usr/local/lib/agent-guards/git-hooks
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

    FROM ghcr.io/anarkiwi/agent-guards:0.5.0 AS guards
    ...
    COPY --from=guards /usr/local/lib/agent-guards/ /usr/local/lib/agent-guards/
    COPY --from=guards /usr/local/bin/pr-wait /usr/local/bin/pr-wait
    COPY --from=guards /usr/local/share/agent-guards/codex/hooks.json /etc/codex/hooks.json
    RUN git config --system core.hooksPath /usr/local/lib/agent-guards/git-hooks
    COPY --from=guards --chown=${UID}:${GID} \
        /usr/local/share/agent-guards/codex/AGENTS.md "${HOME_DIR}/.codex/AGENTS.md"

`/etc/codex` is Codex's system layer, which it treats as managed, so these hooks
run without the per-user `/hooks` trust review; the hooks feature is on by default.

### opencode

    FROM ghcr.io/anarkiwi/agent-guards:0.5.0 AS guards
    ...
    COPY --from=guards /usr/local/lib/agent-guards/ /usr/local/lib/agent-guards/
    COPY --from=guards /usr/local/bin/pr-wait /usr/local/bin/pr-wait
    RUN git config --system core.hooksPath /usr/local/lib/agent-guards/git-hooks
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

    cd render && pytest -n auto --cov=render --cov-fail-under=85
    cd adapters/opencode && node --test guards.test.js
    docker build -t agent-guards:dev . && render/check-image.sh agent-guards:dev
