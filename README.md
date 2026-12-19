# agent-guards

Shared hooks, directives and tools for the agent containers
([claude](https://github.com/anarkiwi/claude),
[chatgpt](https://github.com/anarkiwi/chatgpt),
[openagent](https://github.com/anarkiwi/openagent)).

## Guards

`guards/` holds the PreToolUse and SessionStart hooks. Each reads a hook
payload on stdin and prints a `deny` decision or nothing.

| Guard | Blocks |
| --- | --- |
| `min_comments.py` | Python docstring descriptions over 3 lines (PEP 257, sections excluded), or consecutive comment lines |
| `format_check.py` | `git commit` whose content fails `black` (Python) or `clang-format` (C/C++) |
| `durable_comments.py` | `git commit` whose comments carry a measurement, a percentage, a date, or the story of an earlier version |
| `worktree_guard.py` | a git worktree outside the repo it belongs to |
| `docker_mount_guard.py` | `docker run -v` with a missing source under `/scratch` |
| `wait_guard.py` | wait loops that can hang: `pgrep -f`/`ps` or `gh` polled in a loop, `gh pr checks --watch`, sleeping loops with no `timeout`, `inotifywait` on NFS |
| `worktree_prune.py` | nothing: on SessionStart, removes branches and worktrees already merged upstream |

See [docs/guards.md](docs/guards.md).

## Tools

`pr-wait <PR> [--merge]` waits for a PR's checks and mergeability, optionally
merges it, and exits with a code naming the outcome. See
[docs/tools.md](docs/tools.md).

## Test

    cd guards && pytest -n auto
    cd tools && pytest -n auto
