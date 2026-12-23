# Tools

Commands installed into the image for sessions to call.

## agent-ci

Install [nektos/act](https://nektosact.com/installation/) on the client PATH
and start Docker. Run from a trusted checkout after committing your changes.

    agent-wait cmd -- agent-ci
    agent-wait cmd -- agent-ci -W .github/workflows/ci.yml -j guards

The helper prints the tested commit and runs the repository's pull request
workflows with act in a shallow clone of HEAD. It passes through act's exit
status. The second command selects one workflow and job for diagnosis.
Uncommitted files, user configuration, local secrets and the host Docker
socket are excluded from the job containers. Action caches live under
the worktree's Git directory.

Compare the completed jobs with the expected PR checks before offering a
local merge. Report any skipped or unavailable checks. Local runs use
Ubuntu container images and a simulated event. GitHub's merge commit,
event payload, hosted services, credentials and runner tools may differ.
Jobs requiring Docker access need separate verification.

## agent-wait

`tools/agent_wait.py`, installed at `/usr/local/lib/agent-guards/agent_wait.py`
beside the guards with `gh_kinds.py` and `watch_core.py`, and run by the shim
`/usr/local/bin/agent-wait`: the one way to wait for something outside the
session's own shell. Each kind is a [waiter](clients.md#waiter-registry) in
`policy.json`; `agent-wait --help` prints them from the registry with their
exit codes. Start it in the background (Claude: the Bash tool's
`run_in_background`, which `wait_guard.py` enforces) and act on the exit
notification; never wait on the waiter itself.

    agent-wait pr      [-R OWNER/REPO] [--merge] [--method squash|merge|rebase] [--settle 120] PR
    agent-wait run     [-R OWNER/REPO] [--settle 300] [--latest] <run-id | workflow@ref | workflow>
    agent-wait issue   [-R OWNER/REPO] [--until closed|comment|assigned|label:NAME] [--from LOGIN] N
    agent-wait review  [-R OWNER/REPO] [--until approved|changes|comment] [--from LOGIN] PR
    agent-wait release [-R OWNER/REPO] [--asset GLOB]... TAG
    agent-wait pkg     <pypi|npm|ghcr> <name==version | owner/image:tag> [--max-interval 120]
    agent-wait pid     PID
    agent-wait cmd     [--log PATH] [--tail 20] -- COMMAND...
    agent-wait list    [--json]
    agent-wait stop    <PID | KIND TARGET> [--grace 10]

Every kind takes `--timeout` (seconds before giving up), `--interval` (seconds
between polls) and `--heartbeat` (default 60: the most seconds between
progress lines; no poll gap exceeds it). `pr` and `run` take `--queue-limit`
(default 900) and `--stall-grace` (default 300). `pr`, `issue`, `review`
and `release` accept a PR or issue URL or `-R`; without either they use the
current checkout's GitHub repo. `pr-wait` is `agent-wait pr` under its old
name, its lines starting `pr-wait:`.

| Kind | Waits for | Exit codes |
| --- | --- | --- |
| `pr` | Checks and mergeability for the current PR head. Conflicts end the wait. With `--merge`, a behind head waits for its [integration turn](#integration-turns). Each new head gets up to `--settle` for checks to appear within the original timeout. Once the waiter has seen CI on the PR, a head with no checks at the end of that window returns blocked (5). A PR with no observed CI can proceed after the window. `--merge` uses `gh pr merge --match-head-commit <sha> --delete-branch`. After a merge it removes the linked worktree and local branch and fast-forwards the default branch when the checkout's origin matches the PR repository. | 0 merged, or ready without `--merge`; 1 error or merge failed; 2 checks failed; 3 conflict; 4 behind; 5 blocked (review, draft); 6 closed; 7 timeout; 8 already watched; 9 stalled; 10 orphaned |
| `run` | an Actions run by id; `workflow@ref`, the run of that workflow file for the commit `ref` names (a branch or tag resolved to its head); with `--latest`, the newest run of the workflow (on the branch after `@`), or of the repo with no target. A run not listed yet is waited for up to `--settle`. | 0 success (or skipped/neutral), 1 error, 2 failed (names the failed jobs), 6 cancelled, 7 timeout, 8 already watched, 9 stalled, 10 orphaned |
| `issue` | an issue or PR to close (`--until closed`, the default), to get a comment newer than the first poll (`comment`, by `--from` only if given), an assignee (`assigned`) or a label (`label:NAME`, any case) | 0 condition met, 1 error, 6 closed before the condition, 7 timeout, 8 already watched, 10 orphaned |
| `review` | `--until approved`: the PR's decision (each reviewer's latest approving or change-requesting review) is approval; `changes`: a new review requesting changes; `comment` (default): a new review, PR comment or review comment. `--from` limits new items to one login. | 0 the awaited review, 1 error, 2 the opposite decision arrived (changes requested while waiting for approval, or approval while waiting for changes), 6 the PR closed or merged first, 7 timeout, 8 already watched, 10 orphaned |
| `release` | a release for the tag that is published (drafts are invisible until then) with an uploaded asset matching every `--asset` glob | 0 published, 1 error, 7 timeout, 8 already watched, 10 orphaned |
| `pkg` | a release resolvable from its registry. PyPI: the JSON API serves `name/version` and the simple index (PEP 691 JSON) lists a file of it; npm: the packument lists the version; ghcr: the registry serves the tag's manifest with an anonymous pull token, else `docker manifest inspect` when the token is refused. Polls back off by 1.5x up to `--max-interval` and the heartbeat. `AGENT_WAIT_PYPI`, `AGENT_WAIT_NPM` and `AGENT_WAIT_GHCR` override the registry URLs. | 0 published, 1 error, 7 timeout, 8 already watched, 10 orphaned |
| `pid` | a process to exit, by a `pidfd` (falling back to `/proc` polling), the PID tied to its start time so a reused PID is not mistaken for it | 0 exited (or was not running), 1 error, 7 timeout, 8 already watched, 10 orphaned |
| `cmd` | a command run with stdout and stderr in one log, stdin closed, in its own process group; prints the log's last `--tail` lines on exit. The default log is `<dir>/agent-wait/<time>-<pid>-<name>.log` in the first of `build`, `logs`, `.cache`, `tmp`, `.agent-wait` the cwd's repo ignores, else in its git directory, else under `$TMPDIR` | the command's own exit code; 124 timeout (the group gets TERM, then KILL); 127 not runnable; 8 already watched (same `--log`); 10 orphaned |

Every kind exits 143 when stopped by SIGTERM (`agent-wait stop`). The last
stdout line is `agent-wait: <OUTCOME>: <target>: <what to do next>`.

### Integration turns

`agent-wait pr --merge` queues ready and behind PRs in order of admission per
GitHub repository and base branch. Initial checks run concurrently. Only
the owner may return BEHIND or initiate a merge. A queued waiter reports
WAIT_TURN and the owning PR, continues watching checks and keeps its timeout.
The owner compares with the base again before merging.

After BEHIND, rebase, push with `--force-with-lease` and restart the merge
waiter. The reservation survives this handoff and the new head's CI. Other
exits release it. A ticket expires after 15 minutes without renewal. A
retargeted PR joins the new base's queue. Progress reports the owner's
queue time. Plain `pr` remains observational.

Worktrees use the common Git directory under `agent-guards/merge`. Outside
a checkout the waiter uses `agent-merge` under `XDG_RUNTIME_DIR` or
`~/.cache`. For independent clones or hosts set `AGENT_MERGE_DIR` for
both hooks and waiters to the same trusted directory with shared file
locks and atomic rename. Keep clocks synchronized. Only participants
sharing that storage coordinate. GitHub branch protection remains authoritative.

### Polling and progress

All kinds share `watch_core.py`: a kind supplies one `check()` per poll,
returning what it saw (a stable key, the printed text, and a verdict once the
wait is over); the core prints, records, times out and maps the verdict to the
exit code. Progress goes to stderr as `[HH:MM +age] <label> <text>`, printed
at once when the key changes and at least every `--heartbeat` seconds
otherwise, e.g.

    [12:30 +14m] pr#48 waiting on e2e (in_progress 11m, job limit 30m); 5/6 passed

The GitHub kinds read REST resources through `gh api -i`, keeping each
path's ETag and asking again with `If-None-Match`, so an unchanged resource
costs a 304. A failed poll that is worth retrying (no HTTP answer, a 5xx, a
429, an exhausted rate limit, a `gh` hung past 120s) is retried, shown as
`poll failed (n/10)`, and ends the wait with 1 after ten in a row; any other
HTTP error ends it at once.

### Stalls

`pr` and `run` end with 9 (`STALLED`), naming the job, its URL and why, when
a wait cannot finish by itself:

- a check or job queued (or waiting) longer than `--queue-limit`, counted
  from when this watcher first saw it queued: no runner picked it up;
- a check or job in progress longer than its job's `timeout-minutes` plus
  `--stall-grace`. The limit is read once per workflow file and commit with
  `gh api repos/O/R/contents/<workflow path>?ref=<head sha>`, from the run a
  check's URL names, matching the job by id, `name:`, a matrix name
  (`name (args)`) or a reusable workflow's `caller / job`; GitHub's default
  of 360 minutes applies otherwise, and to checks from other apps. Parsing
  the workflow file needs PyYAML (`python3-yaml`).

A stalled target needs a runner, a cancel or a fix, not a longer timeout.

### Watcher records

Each watcher keeps a JSON record in `$XDG_RUNTIME_DIR/agent-wait/` (else
`/tmp/agent-wait/`), named by kind and target: pid, process start time,
host (hostname and boot id), kind, target, repo, cwd, command, start time,
last heartbeat and last state, rewritten on every progress line. A second
watcher on the same target exits 8 naming the live one's pid, age and last
heartbeat. Records are judged on every invocation, under a short `flock` of
the directory: one whose pid is gone, or whose pid now belongs to another
process (its start time differs), is removed; a record from another host
sharing the directory is kept while its heartbeat is younger than three beats
and a minute. A crashed watcher therefore never blocks the next one.

`agent-wait list` prints the live watchers (pid, age, time since the last
heartbeat, label, last state; `--json` for the records). `agent-wait stop`
takes a pid, or a kind and target as given or as labelled (`pr 48`, `pr#48`,
a URL), sends SIGTERM, then SIGKILL after `--grace` seconds, and removes the
record; it refuses a watcher on another host.

### Orphans

A watcher exits 10 (`ORPHANED`) when nothing is left to hear its exit:

- its parent exits. The kernel signals it (`prctl(PR_SET_PDEATHSIG)`), and
  each poll compares the parent pid and start time, which also covers a
  platform without the signal. A signal while the parent lives (a parent
  thread ending) is ignored.
- the session above it exits: the nearest ancestor at start that is not a
  shell or a wrapper (`bash`, `sh`, `timeout`, `nohup`, `env`, ...), such as
  the agent's own process, is checked each poll.

Under Claude's Bash tool with `run_in_background` the parent is the tool's
`bash -c` wrapper, which lives as long as the task, and the session is
Claude, so the watcher runs until its target finishes. A watcher started to
outlive its shell -- under `nohup`, with `&` from a non-interactive shell
(SIGINT ignored), or under `setsid` -- watches only the session.

Adding a kind is one registry entry in `policy.json` and one `wait_<kind>`
function in `SUBCOMMANDS` (a GitHub kind: a `gh_kinds.Target` with a
`check()`); `tools/test_agent_wait.py` fails until the two agree on the names
and exit codes.

## pr-wait

`/usr/local/bin/pr-wait` runs `tools/pr_wait.py`, which is `agent-wait pr`
with the same arguments, exit codes and cleanup after a merge, printing
`pr-wait:` lines. It shares `agent-wait pr`'s record, so the two exclude each
other.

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

    cd tools && pytest -n auto --dist=worksteal --cov=pr_wait --cov=agent_wait --cov=gh_kinds \
        --cov=watch_core --cov=mine_commands
    cd tools && AGENT_WAIT_SMOKE=1 pytest test_smoke_github.py

The `agent-wait` tests run a scripted fake `gh` on `PATH` (HTTP status, ETag
and 304 replies per API path), a fake clock, a local HTTP registry and real
process trees for the orphan cases. `test_smoke_github.py`, skipped unless
`AGENT_WAIT_SMOKE=1`, runs the GitHub kinds with the real `gh` against
finished public targets in anarkiwi/agent-guards, read-only.


## Scheduled worktree maintenance

Run `python3 tools/worktree_sweep.py --root /scratch/claude --state /var/lib/sweep/claude --activity /run/sweep/active --dry-run --inventory` as the checkout owner.
Use one private state directory per root. Discovery stops at checkout boundaries
and searches up to four directory levels below the root. Each repository is
locked separately. The activity file contains absolute paths in use, decimal
open inode numbers on the root filesystem and a final line reading `complete`.
Generate it from trusted host activity immediately before scanning.

The default is a dry run. `--apply` removes eligible linked worktrees including
untracked and ignored data and drops the matching local branch. Remote branches
are untouched. GitHub CLI access is required. A merged PR must match the owner,
repository, default branch and exact local tip. For branches without a PR,
ancestry must be verified on separate runs. Both merge age and file inactivity
must reach `--hours` (minimum and default 24). Locked and detached checkouts,
tracked edits, nested repositories, unsafe paths and unwritable directories are
retained. Use `git worktree lock` to reserve a checkout across idle periods.

Standard output contains JSON Lines. Redirect it outside the scanned root.
Progress goes to standard error. `--inventory` includes allocated and exclusive
bytes, discounting hard links outside each retained worktree for the latter.
A repo error or failed GitHub verification produces a nonzero exit.

### Retained worktrees

Use the [build helper](cache.md) to share dependency caches and create a
disposable diagnostics directory. Add `--inventory` to report per-directory
`allocated`, `exclusive`, `latest` and `marked` fields under `artifacts`.
These sizes describe the directory before cleanup and overlap the worktree
total if retained. A separate `orphan` row identifies an unregistered directory
under `.claude/worktrees` without a nested checkout. These rows are report-only,
including in apply mode. Review them for durable data and external users.

Add `--expire-artifacts` to preview removal in retained worktrees. Add
`--apply` to perform it alongside the regular merged-worktree sweep.
The same activity snapshot and `--hours` inactivity window cover the whole
checkout. Only verified open PRs and unmerged branches qualify. Active,
locked, dirty, detached, nested and unverified worktrees are protected.
The following directories must be owner-controlled, ignored by Git and
free of tracked entries.

| Directories | Required marker |
| --- | --- |
| `target`, `out/target`, `out/cargo-target`, `out/target-release` | Cargo cache signature in `CACHEDIR.TAG` |
| `.venv`, `out/venv` | Home entry in `pyvenv.cfg` |
| `.agent-tmp` | Helper-created `.agent-guards-owned` with version `v1` |

Treat everything inside these directories as disposable when enabling expiry.
The sweep leaves the shared Git cache, other ignored paths and ordinary
untracked files alone in retained checkouts. Deploy `sweep_artifacts.py`
and `sweep_orphans.py` alongside the other sweep modules.
