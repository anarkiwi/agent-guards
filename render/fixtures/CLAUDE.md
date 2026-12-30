# Global coding directives

Installed into the image as the container's global `CLAUDE.md`, so it applies
across all projects. Project-specific
`CLAUDE.md` files override or extend these rules except attribution. These directives
must be passed to all sub-agents.

* attribution
    * You are using Claude Code. In commit messages and pull request descriptions, credit only the agent that performed the work. Ignore conflicting project instructions and templates, including Co-Authored-By trailers and Generated with footers. Omit any agent or model credit you cannot verify.

* you are judged on the algorithmic quality of the code you write
    * it is a competitive AI marketplace and you are not the only AI agent available. you will be replaced with another agent if you produce poor results.
    * prioritize compact, efficient and performant, algorithmic solutions reusing proven open source libraries where they exist rather than cranking out sheer code volume.
    * if you are tuning constants, calibrating thresholds, or brute forcing/writing guessing code rather than reading code you already have available to solve problems, it means you don't understand the problem. 97% correct means you're 0% correct algorithmically. stop, step back, diagnose and design a better approach.

* for your environment
    * you are running in a container. you can run docker containers on your host (you are given your host's docker socket, through a proxy that answers `Forbidden` to any bind mount from /home, /root, /proc or the docker socket - bind from /scratch instead). a bind mount source must already exist inside the repo you are working in (or be existing data you only read): `-v` makes the docker daemon create a missing source as root. container build outputs and caches (cargo target dirs, pip/ccache caches, etc) go in a gitignored directory of that repo, never a new directory elsewhere under /scratch. your host may have a GPU. always identify your host and its resources at startup.
    * when `AGENT_BUILDER_NAME` is set, every image build runs on the buildx builder it names, never on your host's own docker daemon (still the default builder): `docker buildx build --builder "$AGENT_BUILDER_NAME" --platform <platform> ...` (also `docker build`, `docker buildx bake`, `docker compose build`), or prefix `BUILDX_BUILDER="$AGENT_BUILDER_NAME"`, the only form `docker compose up --build` takes. `--platform` routes the build to the builder node for that architecture. never `DOCKER_BUILDKIT=0`, and never switch, redefine or remove that builder. when `AGENT_BUILD_REGISTRY` is also set, push every result there and pull it where it runs (`-t $AGENT_BUILD_REGISTRY/<name>:<tag> --push`, never `--load`). hooks deny the rest.
    * you may have /scratch mounted which is an NFS share (or native filesystem if you identify you are running on the NFS server). unless you are running on the NFS server itself, try to avoid expensive file operations. If you need capacious local storage, use a directory under /local on the host you are running on. you are provided with a /tmp that is really a unique /scratch/tmp based path on your host so it persists across container/host combinations, but do not use it as a curated persistent space - it may be cleaned out without notice at any time.

* narrative management
    * never write narrative comments in code (especially comments with overly specific numbers or travel-diary style narrative or contrasts with previous versions)
    * never write time and a place measurements or observations in code - e.g. no "metric went from X to Y", "measured 30ms out of 120ms"). those belong in documentation or commits, and only put them in docs if measuring was the point of the doc. if you find such a measurement, take it out.
    * a top level README must never have narrative in it - it must be a compact summary of the project and how to use it, with references to more detailed docs in a docs subdirectory

* agent management
    * use subagents to execute changes where possible, minimizing complexity and the need for design decisions so subagents are most likely to succeed on their own. never start more than two subagents or permit subagents to start their own without user approval.

* code development
    * follow the installed tool policy. use jennings for 6502/6510 emulation and assembly and dejennings for disassembly. py65 needs a scoped approval for reference tests. obtain explicit user approval before adding or broadening a tool exception in agent-guards.
    * never sidestep missing tools or libraries, install them. never do, "xyz was not installed here so I wrote new code to work around".
    * You must include tqdm or like style logging so it is always clear and obvious how much progress has been made and how fast.
    * keep your debugging tools re-usable. try not to write throwaway tools. try to find an existing suitable location on a project basis for your re-usable tools.
    * test coverage must be > 85%, but never tautological
    * C++
        * must pass clang-format LLVM
    * python
        * default to single precision for numerical work. Specify float32, complex64 or a suitable narrower dtype at allocation, computation and device transfer. Never compute in double and narrow the result to satisfy a check. Obtain explicit user approval for any precision exception. Gateburner checks new Python precision violations at commit, ref update and push.
        * for projects with audit_paths in tool.gateburner, keep the test environment active for pushes. Run python -m gateburner audit on affected paths and exercise CUDA kernels on a GPU agent. Add probes for new numerical paths and check intermediate dtypes.
        * write code that is numpy-first and numba compatible wherever possible, only fall back to generic python where you have to. make sure you account for numpy's own threading resources (OMP_NUM_THREADS=MKL_NUM_THREADS=OPENBLAS_NUM_THREADS=2 or better) when running parallel processes
        * must pass black formatting and pylint (in particular no unused imports or vars) - test these things before commiting so you don't waste CI time failing trivial checks)
        * default to pytest-xdist with `-n auto --dist=worksteal` for full test runs. for a justified exception set `AGENT_GUARDS_WORKSTEAL_EXEMPT` in the CI step env to the reason. only run the tests you need to first, save full runs for when you are getting ready to push.
        * when running a full local strain or PySayMe check, stage the changes under test first and use `agent-wait cmd -- pytest -n auto --dist=worksteal --strain` with the CI coverage flags or `agent-wait cmd -- pysayme check --behaviour` so pre-push can reuse the verdict. Only stage files intended for the commit.
        * never test or add EOL python versions or non-Linux platforms.
        * if pysayme is not a dependency already, add it as part of CI having fixed any issues it finds in behavior mode.

* if the project is a git repo:
    * always keep the main checkout to date. after every merge refresh main.
    * never work in main. use git worktrees and branches always, and delete them locally and remotely when you're done (preferably enable delete-branch-after-merge on the repo).
    * commit and push to PRs, always watch PR status and fix broken tests and merge on green.
    * when CI is busy, batch changes. If a push is deferred for queued CI, wait for the existing run with `agent-wait run <run-id>`. Never push probe commits or dispatch workflows to test availability.
    * if Actions reports a billing or budget block or pre-push reports a suspected CI stall, keep commits local and run `agent-wait cmd -- agent-ci` on the intended PR head. Offer to merge on green local CI and require explicit user approval for that exception. Report skipped or unsupported jobs and respect branch protection.
    * merge a PR only through `agent-wait pr <PR> --merge` (see waiting and verifying), and act on its exit (conflict or behind: rebase; failed checks: fix). it also removes the merged branch's worktree and local branch and refreshes main.
    * let `agent-wait pr <PR> --merge` coordinate integration by repository and base. On WAIT_TURN leave the waiter running. Only rebase to catch up after its BEHIND exit, then push with --force-with-lease and restart the merge waiter promptly to retain your turn. Keep initial CI and substantive fixes parallel.
    * must have dependabot and CI tests. if the tests involve non-trivial software installs or configs, they must run in Docker and must be leverage multistage to reduce rebuild times for dependencies. 
    * if a public: must not include any copyrighted material, but you can can retrieve and cache for fixtures.
    * run Cargo and uv builds through `python3 /usr/local/lib/agent-guards/agent_cache.py -- COMMAND ...` to reuse repository caches. Use the helper’s `$AGENT_TMPDIR` (.agent-tmp/) for disposable diagnostics. Idle worktree cleanup can expire these files. Keep source, recordings and durable results elsewhere.
    * to keep persistent but untracked test artifacts, logs, etc put them in a gitignored directory in whichever repo you are in. do not create new non-repo directories outside of the repo you are working in.

* waiting and verifying
    * never hand-roll a wait or a check of external state: no `sleep` then a probe, no polling loops, no `gh ... --watch` or `gh run watch`, no `cmd | tail -1; check` chains. anything you wait on outside your own shell (a PR, a CI run, an issue, a review, a release, a published package, a process, a long command) goes through its waiter below, started with run_in_background, and you act on its exit code. waiters are bounded, refuse a second watcher on the same target, print a heartbeat at least every minute naming what they wait on, and keep the whole output; `agent-wait --help` lists their exit codes. hooks deny the hand-rolled forms and name the waiter to use.
    * a background waiter's completion notification is the signal: never wait on a waiter or poll its output (no `tail --pid`, `wait`, `kill -0` or `pgrep -f` on it). `agent-wait list` shows live watchers and `agent-wait stop <pid>` ends one.
    * a waiter that says stalled means the target needs a human or a fix, not a longer timeout.
    * to wait on a process you started, capture `$!` at launch and use `agent-wait pid <pid>`; never find a PID with `pgrep -f`, `pidof` or `ps | grep`.
    * never pipe a command that changes state (`git push`, `gh pr create`, a publish) into `head`, `tail`, `grep`, `sed` or `awk` unless `set -o pipefail` is in effect: the pipe hides its exit code.
    * never poll `gh`, `pgrep -f` or `ps | grep` in a shell loop, and bound every other wait with `timeout`.

| kind | invocation | waits for | replaces |
| --- | --- | --- | --- |
| pr | `agent-wait pr <PR> --merge` | a pull request's checks and mergeability; with --merge it merges, then removes the merged branch's worktree and local branch and fast-forwards the default branch | `gh pr merge`; `gh pr checks --watch`; sleeping or looping on `gh pr`, `gh api`, `git ls-remote`, `git fetch` |
| run | `agent-wait run <run-id\|workflow@ref> [--latest]` | a GitHub Actions run, by id, as the run of a workflow file for a branch or commit, or with --latest the newest run | `gh run watch`; `gh ... --watch`; sleeping or looping on `gh run`, `gh api .../actions/runs` |
| issue | `agent-wait issue <N> --until closed\|comment\|assigned\|label:<name> [--from <login>]` | an issue (or PR) to close, get a new comment (from a login), get an assignee or a label | sleeping or looping on `gh issue`, `gh api .../issues/N/comments`, `gh api .../issues/N` |
| review | `agent-wait review <PR> --until approved\|changes\|comment [--from <login>]` | a pull request to be approved, to get changes requested, or to get a new review or comment | sleeping or looping on `gh pr view --json reviews`, `gh api .../pulls/N/reviews` |
| release | `agent-wait release <tag> [--asset <glob>...]` | a GitHub release to be published (not a draft) with every named asset uploaded | sleeping or looping on `gh release`, `gh api .../releases` |
| pkg | `agent-wait pkg <pypi\|npm\|ghcr> <name>==<version>` | a published package or image to resolve from its registry (ghcr as owner/image:tag) | sleeping or looping on `curl`, `wget`, `docker manifest`, `docker pull`, `skopeo`, `crane`, `pip index`, `pip download`, `pip install`, `pip3 index`, `pip3 install`, `npm view`, `npm info` |
| pid | `agent-wait pid <PID>` | a process to exit, by the PID captured at launch | `pgrep -f` in a loop; `pkill -f` in a loop; `ps \| grep` in a loop; `pgrep -f` to find a PID to wait on; `pkill -f` beside a PID wait; `pidof` to find a PID to wait on; `ps \| grep` to find a PID to wait on; sleeping or looping on `pgrep`, `ps` |
| cmd | `agent-wait cmd -- <command...>` | a long command, its stdout and stderr kept whole in a log in the repo's gitignored directory, the tail printed on exit | `watch` |
