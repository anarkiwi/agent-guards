# agent-guards

Shared hooks, directives and tools for the agent containers
([claude](https://github.com/anarkiwi/claude),
[chatgpt](https://github.com/anarkiwi/chatgpt),
[openagent](https://github.com/anarkiwi/openagent)).

## Guards

`guards/` holds the PreToolUse and SessionStart hooks, the git hooks and the git
wrapper that enforce the commit checks. Each agent hook reads a hook payload on
stdin and prints a `deny` decision or nothing.

| Guard | Blocks |
| --- | --- |
| `min_comments.py` | Python docstring descriptions over 3 lines (PEP 257, sections excluded), or consecutive comment lines |
| `tool_policy.py` | restricted tool installations and uses in shell commands and outgoing branches. See [approvals](docs/guards.md#restricted-tools) |
| `precision_check.py` | new Python double-precision operations and untyped accelerator transfers at commit, ref update and push. See [precision](docs/guards.md#precision-checks) |
| `precision_audit.py` | pushes failing the configured [runtime precision audit](docs/guards.md#precision-checks) on the outgoing tree |
| `pre_push.py` | pushes requiring unavailable PyPI distributions or failing Rust workspace formatting or Clippy. Warns about CI pytest runs missing work stealing |
| `pre_commit.py`, `pre_merge_commit.py` | git hooks: a commit or merge whose staged content fails the `format_check.py` or `durable_comments.py` checks; then run the repo's own hook |
| `ref_transaction.py` | git reference-transaction hook (authoritative): any ref update moving a branch or `HEAD` onto new commits that fail those checks, `--no-verify`, cherry-pick, revert, am, rebase and plumbing included |
| `git_wrapper.py` | `/usr/local/bin/git`: a command run with `core.hooksPath` overridden, config writes and aliases that would skip the hooks, `--no-verify`, judged on the expanded argv |
| `hook_bypass_guard.py` | early feedback on commands skipping or replacing the commit hooks: `--no-verify`, `git commit -n`, `core.hooksPath` writes, bypassing aliases, `GIT_CONFIG_*` |
| `format_check.py` | `git commit` whose content fails `black` (Python, at the version CI runs) or `clang-format` (C/C++) or `rustfmt` (Rust), early, where predictable |
| `tool_version_guard.py` | `black` or `pylint` run at a version other than the one the repo's CI runs over the same paths (`format_check.py` applies the same check to `black` at commit time) |
| `durable_comments.py` | `git commit` whose comments carry a measurement, a percentage, a date, or the story of an earlier version, early, where predictable |
| `worktree_guard.py` | a git worktree outside the repo it belongs to |
| `docker_mount_guard.py` | `docker run -v` with a missing source under `/scratch` |
| `build_guard.py` | in a session handed a buildx builder (`AGENT_BUILDER_NAME`): an image build (`docker build`, `buildx build`, `buildx bake`, `compose build`, `compose up --build`) that does not select it by `--builder` or `BUILDX_BUILDER`, `DOCKER_BUILDKIT=0`, and `docker buildx` commands that switch, redefine or remove it; with `AGENT_BUILD_REGISTRY` set, a result not pushed under that registry |
| `wait_guard.py` | hand-rolled waits and checks the waiter registry replaces (`gh pr merge`, `gh run watch`, `gh ... --watch`, `watch`, probes polled in a loop or after a `sleep`), a PID found by `pgrep -f`/`pidof`/`ps \| grep` for a PID wait, a wait on a waiter, a state-changing command piped into `tail`/`grep` without `pipefail`, `agent-wait` outside the background in Claude, sleeping loops with no `timeout`, `inotifywait` on NFS |
| `worktree_prune.py` | nothing: on SessionStart, removes branches and worktrees already merged upstream |

See [docs/guards.md](docs/guards.md), including the
[commit enforcement](docs/guards.md#commit-enforcement) layers and their known gaps.

## Tools

`agent-wait <pr|run|issue|review|release|pkg|pid|cmd> ...` waits for one thing
outside the shell (a PR, an Actions run, an issue, a review, a release, a
published package, a process, a long command), bounded, one watcher per
target, with a heartbeat at least every minute, and exits with a code naming
the outcome, including stalled (a job queued with no runner or past its
timeout) and orphaned (its parent or session gone). `agent-wait list` and
`agent-wait stop` show and end live watchers. The kinds and the hand-rolled
waits each replaces are the `waiters` registry in [policy.json](policy.json),
which also drives `wait_guard.py` and the directives. `pr-wait` is
`agent-wait pr` under its old name.
`tools/mine_commands.py` extracts shell calls from session logs and reports
which the guards deny. See [docs/tools.md](docs/tools.md).

`fleet/known_hosts.py` builds the read-only ssh known_hosts and ssh_config a
client container trusts, from GitHub's keys and an ansible inventory. See
[docs/fleet.md](docs/fleet.md).

`fleet/builder.py` passes a host's remote buildx builder (`finf-build`) into a
client container. See [docs/fleet.md](docs/fleet.md#remote-builder).

## Image

`ghcr.io/anarkiwi/agent-guards:<VERSION>` carries the guards, `agent-wait`, `pr-wait`, and
each client's hook configuration and directives, rendered from
[policy.json](policy.json) and [directives/AGENTS.md.j2](directives/AGENTS.md.j2)
by `render/render.py`. A client consumes it with
`FROM ghcr.io/anarkiwi/agent-guards:<VERSION> AS guards` and `COPY --from=guards`;
opencode runs the guards through the plugin in `adapters/opencode/`. Merging a
`VERSION` bump publishes a release. See [docs/clients.md](docs/clients.md).

## Test

    cd guards && pip install gateburner==0.11.0 && pytest -n auto --dist=worksteal
    cd tools && pytest -n auto --dist=worksteal
    cd tools && AGENT_WAIT_SMOKE=1 pytest test_smoke_github.py
    cd fleet && pytest -n auto --dist=worksteal
    docker build -t agent-guards:dev . && fleet/e2e_builder.sh agent-guards:dev
    cd render && pytest -n auto --dist=worksteal
    cd adapters/opencode && node --test guards.test.js
    docker build -t agent-guards:dev . && render/check-image.sh agent-guards:dev
    render/client-e2e.sh <client image> agent-guards:dev
