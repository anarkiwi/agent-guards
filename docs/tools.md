# Tools

Commands installed into the image for sessions to call.

## agent-wait

`tools/agent_wait.py`, installed at `/usr/local/lib/agent-guards/agent_wait.py`
beside the guards and run by the shim `/usr/local/bin/agent-wait`: the one way
to wait for something outside the session's own shell. Each kind is a
[waiter](clients.md#waiter-registry) in `policy.json`; `agent-wait --help`
prints them from the registry with their exit codes. Start it in the
background (Claude: the Bash tool's `run_in_background`, which `wait_guard.py`
enforces) and act on the exit notification.

    agent-wait pr  [-R OWNER/REPO] [--merge] [--method squash|merge|rebase] PR
    agent-wait run [-R OWNER/REPO] [--settle 300] <run-id | workflow@ref>
    agent-wait pkg <pypi|npm|ghcr> <name==version | owner/image:tag> [--max-interval 120]
    agent-wait pid PID
    agent-wait cmd [--log PATH] [--tail 20] -- COMMAND...

Every kind takes `--timeout` (seconds before giving up) and `--interval`
(seconds between polls or progress lines). Progress goes to stderr as
`agent-wait <kind> <target> [m:ss] #<poll> <state>`, printed when the state
changes and at least every five minutes; the last stdout line is
`agent-wait: <OUTCOME>: <target>: <what to do next>`. One watcher per target:
a `flock` under `$XDG_RUNTIME_DIR` (else `/tmp`) `/agent-wait/` makes a second
exit with code 8 (`pr` shares `pr-wait`'s lock, so the two exclude each other).

| Kind | Waits for | Exit codes |
| --- | --- | --- |
| `pr` | exactly `pr-wait` (below); with `--merge`, after the merge it prunes the PR's branch in the current checkout with `worktree_prune.prune(only=...)`: removes its linked worktree and local branch once origin holds the squash, and fast-forwards the default branch. It skips this when the checkout's `origin` is not the PR's repo, and keeps the session's own worktree and the main worktree. | as `pr-wait` |
| `run` | an Actions run, by id, or `workflow@ref`: the run of that workflow file for the commit `ref` (a branch or tag is resolved to its head commit with `gh api`), waiting up to `--settle` seconds for the run to appear | 0 success (or skipped/neutral), 1 error, 2 failed (names the failed jobs), 6 cancelled, 7 timeout, 8 already watched |
| `pkg` | a release resolvable from its registry. PyPI: the JSON API serves `name/version` and the simple index (PEP 691 JSON) lists a file of it; npm: the packument lists the version; ghcr: the registry serves the tag's manifest with an anonymous pull token, else `docker manifest inspect` when the token is refused. Polls back off by 1.5x up to `--max-interval`. `AGENT_WAIT_PYPI`, `AGENT_WAIT_NPM` and `AGENT_WAIT_GHCR` override the registry URLs. | 0 published, 1 error, 7 timeout, 8 already watched |
| `pid` | a process to exit, by a `pidfd` (falling back to `/proc` polling), so nothing matches its own command line | 0 exited (or was not running), 1 error, 7 timeout, 8 already watched |
| `cmd` | a command run with stdout and stderr in one log, stdin closed, in its own process group; prints the log's last `--tail` lines on exit. The default log is `<dir>/agent-wait/<time>-<pid>-<name>.log` in the first of `build`, `logs`, `.cache`, `tmp`, `.agent-wait` the cwd's repo ignores, else in its git directory, else under `$TMPDIR` | the command's own exit code; 124 timeout (the group gets TERM, then KILL); 127 not runnable; 8 already watched (same `--log`) |

Adding a kind is one registry entry in `policy.json` and one `wait_<kind>`
function in `SUBCOMMANDS`; `tools/test_agent_wait.py` fails until the two agree
on the names and exit codes.

## pr-wait

`tools/pr_wait.py`, installed as `/usr/local/bin/pr-wait` and imported by
`agent-wait pr`: waits for a GitHub pull request, and optionally merges it.
It is kept for compatibility; `agent-wait pr` is the same wait plus the
cleanup after a merge. Start it with the Bash tool's `run_in_background`; the
harness reports its exit.

    pr-wait [-R OWNER/REPO] [--merge] [--method squash|merge|rebase]
            [--timeout 3600] [--interval 30] [--settle 120] PR

Each poll reads the PR's state, mergeability, merge state and check rollup with
`gh pr view`. It logs a progress line whenever that summary changes, and at
least every few minutes, and ends with one line
`pr-wait: <OUTCOME>: <url>: <what to do next>`.

| Exit | Outcome | Next step |
| --- | --- | --- |
| 0 | `MERGED`, or `READY` without `--merge` | none |
| 1 | `ERROR`, `MERGE_FAILED` | read gh's error |
| 2 | `CHECKS_FAILED` | fix the named checks, push, rerun |
| 3 | `CONFLICT` | rebase onto the base, force-push, rerun |
| 4 | `BEHIND` | `gh pr update-branch` or rebase, rerun |
| 5 | `BLOCKED` (review required, draft, ...) | satisfy the requirement, rerun |
| 6 | `CLOSED` | reopen |
| 7 | `TIMEOUT` | rerun, or investigate the stuck check |
| 8 | `ALREADY_WATCHING` | wait for the running pr-wait |

A conflict ends the wait at once, even while checks are pending, since the PR
cannot merge until it is rebased. Checks that have not appeared yet are waited
for up to `--settle` seconds. `--merge` merges with
`gh pr merge --match-head-commit <sha> --delete-branch`, so a commit pushed after
the checks passed is never merged unchecked; a new head restarts the wait. One
pr-wait per PR: a `flock` on `$XDG_RUNTIME_DIR` (else `/tmp`)
`/pr-wait/<owner>-<repo>-<number>.lock` makes a second exit with code 8.

## mine_commands.py

`tools/mine_commands.py`, a development tool that is not installed: extracts
every shell call from session logs and judges each with the current
`wait_guard.py`, to find hand-rolled waits the guard misses or ordinary
commands it denies.

    tools/mine_commands.py [--claude DIR] [--codex DIR] [--opencode DIR] \
        [-o build/mined.json] [--denied-only]

| Client | Default root | Read |
| --- | --- | --- |
| Claude Code | `~/.claude/projects` | `*.jsonl`, `tool_use` items named `Bash` (with `run_in_background` and the entry's `cwd`) |
| Codex | `~/.codex/sessions` | `*.jsonl` rollouts, `function_call` items named `shell`, `exec_command`, `shell_command` or `local_shell`, and `local_shell_call` items; `bash -lc SCRIPT` becomes `SCRIPT` |
| opencode | `~/.local/share/opencode/storage/part` | `*.json` tool parts with `tool` `bash` |

Each distinct call is judged in its client's payload shape (so Claude's
foreground `agent-wait` rule applies to Claude calls only) and written to the
JSON file with its source, cwd, occurrence count and the denial keys. A
progress bar tracks the files; a summary on stderr counts each denial key with
a few examples. The output holds commands verbatim from private sessions, so
keep it in the gitignored `build/` and copy only chosen examples into tests.

## Test

    cd tools && pytest -n auto --cov=pr_wait --cov=agent_wait --cov=mine_commands

The `agent-wait` tests run a fake `gh` on `PATH`, a local HTTP registry and real
child processes.

