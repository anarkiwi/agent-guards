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
| `wait_guard.py` | wait loops that can hang: `pgrep -f`/`ps` or `gh` polled in a loop, `gh pr checks --watch`, sleeping loops with no `timeout`, `inotifywait` on NFS |
| `worktree_prune.py` | nothing: on SessionStart, removes branches and worktrees already merged upstream |

See [docs/guards.md](docs/guards.md).

## Tools

`pr-wait <PR> [--merge]` waits for a PR's checks and mergeability, optionally
merges it, and exits with a code naming the outcome. See
[docs/tools.md](docs/tools.md).

`fleet/known_hosts.py` builds the read-only ssh known_hosts and ssh_config a
client container trusts, from GitHub's keys and an ansible inventory. See
[docs/fleet.md](docs/fleet.md).

## Image

`ghcr.io/anarkiwi/agent-guards:<VERSION>` carries the guards, `pr-wait`, and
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
