# agent-guards

Shared hooks, directives and tools for the agent containers
([claude](https://github.com/anarkiwi/claude),
[chatgpt](https://github.com/anarkiwi/chatgpt),
[openagent](https://github.com/anarkiwi/openagent)).

## Guards

`guards/` holds the PreToolUse and SessionStart hooks, and a git pre-commit
hook. Each agent hook reads a hook payload on stdin and prints a `deny`
decision or nothing.

| Guard | Blocks |
| --- | --- |
| `min_comments.py` | Python docstring descriptions over 3 lines (PEP 257, sections excluded), or consecutive comment lines |
| `pre_commit.py` | git pre-commit hook: a commit whose staged content fails the `format_check.py` or `durable_comments.py` checks; then runs the repo's own hook |
| `hook_bypass_guard.py` | commands skipping or replacing the commit hooks: `--no-verify`, `git commit -n`, `core.hooksPath`, `GIT_CONFIG_GLOBAL`/`SYSTEM`/`NOSYSTEM` |
| `format_check.py` | `git commit` whose content fails `black` (Python) or `clang-format` (C/C++), early, where predictable |
| `durable_comments.py` | `git commit` whose comments carry a measurement, a percentage, a date, or the story of an earlier version, early, where predictable |
| `worktree_guard.py` | a git worktree outside the repo it belongs to |
| `docker_mount_guard.py` | `docker run -v` with a missing source under `/scratch` |
| `wait_guard.py` | hand-rolled waits and checks the waiter registry replaces (`gh pr merge`, `gh run watch`, `gh ... --watch`, `watch`, probes polled in a loop or after a `sleep`), a state-changing command piped into `tail`/`grep` without `pipefail`, `agent-wait` outside the background in Claude, sleeping loops with no `timeout`, `inotifywait` on NFS |
| `worktree_prune.py` | nothing: on SessionStart, removes branches and worktrees already merged upstream |

See [docs/guards.md](docs/guards.md).

## Tools

`agent-wait <pr|run|pkg|pid|cmd> ...` waits for one thing outside the shell (a
PR, an Actions run, a published package, a process, a long command), bounded,
one watcher per target, and exits with a code naming the outcome. The kinds
and the hand-rolled waits each replaces are the `waiters` registry in
[policy.json](policy.json), which also drives `wait_guard.py` and the
directives. `pr-wait` remains as an alias of `agent-wait pr` without cleanup.
`tools/mine_commands.py` extracts shell calls from session logs and reports
which the guards deny. See [docs/tools.md](docs/tools.md).

`fleet/known_hosts.py` builds the read-only ssh known_hosts and ssh_config a
client container trusts, from GitHub's keys and an ansible inventory. See
[docs/fleet.md](docs/fleet.md).

## Image

`ghcr.io/anarkiwi/agent-guards:<VERSION>` carries the guards, `agent-wait`, `pr-wait`, and
each client's hook configuration and directives, rendered from
[policy.json](policy.json) and [directives/AGENTS.md.j2](directives/AGENTS.md.j2)
by `render/render.py`. A client consumes it with
`FROM ghcr.io/anarkiwi/agent-guards:<VERSION> AS guards` and `COPY --from=guards`;
opencode runs the guards through the plugin in `adapters/opencode/`. Merging a
`VERSION` bump publishes a release. See [docs/clients.md](docs/clients.md).

## Test

    cd guards && pytest -n auto
    cd tools && pytest -n auto
    cd fleet && pytest -n auto
    cd render && pytest -n auto
    cd adapters/opencode && node --test guards.test.js
    docker build -t agent-guards:dev . && render/check-image.sh agent-guards:dev
