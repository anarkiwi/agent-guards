# Tools

Commands installed into the image for sessions to call.

## pr-wait

`tools/pr_wait.py`, installed as `/usr/local/bin/pr-wait`: the one way to wait
for a GitHub pull request, and optionally merge it. Start it with the Bash
tool's `run_in_background`; the harness reports its exit.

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

Test with `cd tools && pytest -n auto`.
