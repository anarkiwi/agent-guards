# Guards

Agent hooks under `guards/`. Most are PreToolUse guards: each reads a hook
payload (`tool_name`, `cwd`, `tool_input`) on stdin and, on a violation,
prints a `deny` decision (`hookSpecificOutput.permissionDecision`) on stdout;
silence (exit 0, no output) allows the call. `worktree_prune.py` is a
SessionStart hook that tidies merged branches before the session begins, and
`pre_commit.py`, `pre_merge_commit.py`, `ref_transaction.py` and
`git_wrapper.py` enforce the commit checks in git itself (see
[Commit enforcement](#commit-enforcement)).

Guards run on the system `python3`, pinned by shebang so a session's activated
venv does not shadow it; their third-party dependencies `pygments`, `yaml` and
`packaging` come from apt as `python3-pygments`, `python3-yaml` and
`python3-packaging`. `commits.py` and `ci_versions.py` are shared modules
imported by the guards, so they are installed beside them under their module
names.

## Payloads

The same guards serve Claude Code, OpenAI Codex CLI and opencode, and the
`deny` output above works unchanged for each.

| Field | Claude Code | Codex CLI |
| --- | --- | --- |
| shell call | `tool_name` `Bash`, `tool_input.command` | the same |
| file edit | `Write`, `Edit`, `MultiEdit`, `NotebookEdit` | `apply_patch`, patch text in `tool_input.command` |
| `cwd` | session directory | the call's resolved working directory, which may be a subdirectory |
| project | `CLAUDE_PROJECT_DIR` | `workspace_roots`; the launcher exports `AGENT_PROJECT_DIR` |

Codex PreToolUse payloads also carry `session_id`, `turn_id`,
`transcript_path`, `hook_event_name`, `model`, `permission_mode`,
`tool_use_id` and optionally `agent_id`, `agent_type`, `parent_tool_use_id`,
`workspace_cwd` and `tool_target_is_remote`; the guards ignore them. Its
SessionStart payload carries `session_id`, `transcript_path`, `cwd`,
`hook_event_name`, `model` and `source` (`startup`, `resume`, ...).

The project directory, used by `worktree_guard.py` and `worktree_prune.py`, is
the first of: `CLAUDE_PROJECT_DIR`, `AGENT_PROJECT_DIR`, the first entry of the
payload's `workspace_roots`, the payload's `cwd`, the hook's own working
directory.

## min_comments.py

Enforces the directive to minimize narrative comments in Python. Denies a write
when the added text contains:

- a docstring (module, class, or function) whose description exceeds one summary
  line plus 3 lines of elaboration (PEP 257), or
- a run of two or more consecutive full-line `#` comments.

Docstrings are located with `ast`; only the free-text description is counted —
Google- and NumPy-style sections (`Args`, `Returns`, `Raises`, `Parameters`,
…) and blank lines are excluded. Comment runs are found with `tokenize` (inline
trailing comments and comments separated by a blank line are allowed). Malformed
payloads or unparseable fragments fall through to *allow*. Non-Python paths are
ignored; `.py`, `.pyi` and `.ipynb` cells are scanned.

A Codex `apply_patch` is parsed with `commits.parse_patch()`: an `Add File`
section is scanned as a whole new file, like `Write`; each hunk of an
`Update File` section is scanned as its new side (context and added lines, in
order), like an `Edit` `new_string`; the `Move to` path decides whether it is
Python; `Delete File` adds nothing. A patch that does not parse is allowed,
since Codex would reject it too.

## Commit enforcement

The formatting and comment checks (`format_check.py`, `durable_comments.py`)
are enforced in layers, each a backstop for the one before:

1. **PreToolUse guards (early feedback).** `format_check.py` and
   `durable_comments.py` predict a commit's content from the `Bash` command and
   deny it before it runs, only where that prediction is sure (see
   [commits.py](#commitspy)); `hook_bypass_guard.py` denies commands that would
   skip or replace the hooks. They read the command text, so a determined
   rewording passes them; they exist to say so early and plainly.
2. **git wrapper.** `git_wrapper.py`, linked as `/usr/local/bin/git` ahead of
   `/usr/bin/git` on `PATH` (see [git_wrapper.py](#git_wrapperpy)). It sees the
   argv after the shell has expanded it, so quoting, variables and command
   substitutions no longer hide anything, and it asks git itself what
   `core.hooksPath` and any alias resolve to.
3. **pre-commit and pre-merge-commit hooks.** `pre_commit.py` and
   `pre_merge_commit.py`, run by git from the system `core.hooksPath`
   (`/usr/local/lib/agent-guards/git-hooks`) for every `git commit` and every
   merge git commits by itself, however the command was started. They check the
   staged content and give the friendliest message, before the commit exists.
4. **reference-transaction hook (authoritative).** `ref_transaction.py` runs
   for every ref update, including those `--no-verify`, `cherry-pick`, `revert`,
   `am`, `rebase`, `merge`, `commit-tree` with `update-ref`, `reset` and
   `branch` make, and aborts the update when the commits it brings in fail the
   checks (see [ref_transaction.py](#ref_transactionpy)).
5. **CI.** The client repos' own CI runs the formatters and the comment survey
   on what is pushed: the final backstop for what no local layer can see.

### commit-msg

`commit_msg.py` runs the repository's own `commit-msg` hook first, then checks
the resulting message with `git interpret-trailers --parse`. It rejects a
`Co-authored-by` trailer identifying another supported client by name or known
bot address. Human co-authors and messages without agent credits are allowed.

- Codex uses `CODEX_THREAD_ID` or `CODEX_SESSION_ID`.
- Claude Code uses `CLAUDECODE` or `CLAUDE_CODE_ENTRYPOINT`.
- OpenCode uses `OPENCODE` or `OPENAGENT_MODEL`.

If no client or multiple clients match, the repository hook still runs and the
guard skips attribution checks. Commands that skip `commit-msg` and PR descriptions
are covered only by the global attribution directive.

### pre-commit and pre-merge-commit

`pre_commit.py` reads every staged file from the index git hands it
(`GIT_INDEX_FILE`, so `commit -a` and `commit <pathspec>` see exactly what they
record), runs the `format_check.py` and `durable_comments.py` checks, prints
their reasons to stderr and exits 1 on any finding. A missing formatter fails
the commit with an install message. With nothing staged it skips its own
checks. While a merge is being concluded (`MERGE_HEAD`), a file whose staged
content equals its content in a merged parent is not checked: that work is not
new. `pre_merge_commit.py` does the same for a merge git commits without
stopping; git writes `MERGE_HEAD` only after that hook, so the merged parents
come from the commits named in `GIT_REFLOG_ACTION` (`merge <commit>...`), or
`FETCH_HEAD` for a pull. Each then runs the repo's own hook of the same name,
`$(git rev-parse --git-common-dir)/hooks/<name>`, when that is executable,
with the same arguments and stdin, and returns its status, so a repo's hook
still runs although the system `core.hooksPath` hides it.

### ref_transaction.py

The authoritative check. git runs the `reference-transaction` hook for every
ref update with the state (`prepared`, `committed`, `aborted`) as its argument
and `<old> <new> <ref>` lines on stdin; a non-zero exit in `prepared` aborts
the whole transaction, so the commit object may exist but no branch moves onto
it. In `prepared`:

- Only `refs/heads/*` and `HEAD` count. Remote-tracking refs, tags, notes,
  `refs/stash` and pseudo-refs (`ORIG_HEAD`, `CHERRY_PICK_HEAD`, ...) are
  ignored, as are deletions and symbolic values.
- The commits checked are those the new values reach and no existing ref
  reaches (`rev-list <new>... --not --exclude=refs/stash --all`, evaluated
  before the refs move). So a fast-forward to fetched work, a branch created at
  an existing commit, `git pull --ff-only`, `git clone` (which writes the
  remote refs first) and the final branch update of a rebase (whose commits
  `HEAD` already holds) check nothing; a stash turned into a branch is checked.
- Each commit is checked on the regular files whose content differs from every
  one of its parents (all files of a root commit), read from the object store
  with one `cat-file --batch`, never from the worktree. A clean merge of work
  already checked therefore adds nothing; a conflict resolution, a cherry-pick,
  a revert or an amend is checked on what it changes. A file already checked
  with the same content earlier in the transaction is skipped.
- Past `MAX_COMMITS` (64) new commits, each tip of the new history is checked
  instead on its net change from the commits it grew from, with a note saying
  so; one progress line per commit goes to stderr when there is more than one.
- A git failure while listing or reading the commits refuses the update with
  its error, rather than letting it through unchecked.

Findings print the same reasons as `pre_commit.py`, headed by the commit and
its subject, then say that `--no-verify` does not skip the check. In every
state the repo's own `reference-transaction` hook, if executable, then runs
with the same argument and stdin. A transaction that moves no branch to a new
commit costs one `rev-list`; the checks load only when there is something to
check.

### git_wrapper.py

Installed as `/usr/local/lib/agent-guards/git-wrapper`, a shim running
`/usr/bin/python3 -I -S git_wrapper.py <hooks dir> "$@"`, which clients link as
`/usr/local/bin/git` (see [clients.md](clients.md#consuming-the-image)). Before
it `exec`s `/usr/bin/git` with the argv unchanged (so exit status, stdio and
signals are git's own), it refuses, with exit 1 and a message naming the fix:

- **a command git would run with another hooks path.** One query,
  `/usr/bin/git <global options> config --get-regexp '^(core\.hookspath|alias\.<sub>)$'`,
  repeats the command's `-C`, `-c`, `--git-dir`, `--work-tree`,
  `--config-env` and `--bare` and inherits its environment, so
  `GIT_CONFIG_COUNT`/`KEY_n`/`VALUE_n`, `GIT_CONFIG_PARAMETERS`, includes and
  local, worktree and global config all apply exactly as for the real command.
  A value other than the hooks directory is refused with its scope and origin
  (`config --show-origin --show-scope`). No value at all means the system
  config was bypassed (`GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_SYSTEM`) and is
  refused, except outside a repo or in a repo under `/tmp`, where throwaway
  test repos live. `git config` itself is exempt from this check, so the
  setting can always be removed.
- **a config write that would change the hooks path**: setting
  `core.hooksPath` (any case, legacy or `git config set` syntax, any scope) to
  anything but the hooks directory, unsetting it at `--system`, an
  `include.path`/`includeIf.*.path` naming a file that sets it (resolved
  relative to the config file being written), an alias whose expansion names
  it, an alias that skips the hooks, or any shell alias (`!...`), since a shell
  alias runs git without the wrapper. Unsetting `core.hooksPath` at a lower
  scope restores the system value and passes.
- **--no-verify**: `commit`, `merge`, `am`, `cherry-pick`, `revert`, `rebase`,
  `push` and `pull` with `--no-verify` or an abbreviation git accepts
  (`--no-veri`...), and `commit -n` alone or clustered, before `--`; a commit
  message is not an option.
- **aliases resolving to any of these**: an invocation whose subcommand is an
  alias is judged on its expansion, followed through chained aliases; a shell
  alias is refused when it names `hooksPath`, `GIT_CONFIG`, `--no-veri` or runs
  a git command that skips the hooks. Aliases of the commands checked here are
  ignored, as git ignores them.
- **planting a commit where the reference-transaction check trusts it**:
  `update-ref` of a `refs/remotes/` or `refs/tags/` ref, and `git tag` of a
  commit no ref other than `refs/stash` reaches.

Read-only queries (`config --get`, `--get-all`, `--list`, `--show-origin`, a
key with no value) pass. The hooks and guards call `/usr/bin/git` directly
(`commits.GIT`), and git runs hooks and shell aliases with its exec path first
on `PATH`, so neither passes back through the wrapper. A normal command costs
one Python start and one `git config` call before the `exec`.

### Known gaps

- Running `/usr/bin/git` (or `/usr/lib/git-core/git`) directly skips only the
  wrapper: the hooks still run from the system config. But such a call with
  `-c core.hooksPath=...`, `GIT_CONFIG_NOSYSTEM=1` or a planted config skips
  every hook, the reference-transaction check included, and no hook can detect
  that it was not run. `hook_bypass_guard.py` denies the plain spellings; CI is
  the backstop.
- Commits reachable from a tag or remote-tracking ref are trusted. The wrapper
  refuses planting a dangling commit there with `git tag` and `update-ref`,
  but a local `git fetch . <commit>:refs/remotes/...` or `/usr/bin/git` can
  still do it.
- Fetching straight into a local branch (`git fetch origin pull/1/head:pr`)
  checks the fetched commits, since no ref held them before; unformatted
  upstream work fetched that way is refused. Fetch into remote-tracking refs
  and branch from there instead.
- Only `commit-msg`, `pre-commit`, `pre-merge-commit`, `pre-push` and `reference-transaction` chain to the
  repo's own hooks; the system `core.hooksPath` still hides a repo's other hooks
  (e.g. `prepare-commit-msg`).

## PyPI checks at push

For an existing branch the hook compares the remote tip and outgoing commit.
For a new branch it follows the first parent to the remote-tracking history.
If the baseline is unavailable, all declarations in the outgoing tree are new.
Each changed file is compared as a set of requirements. Reordering or removing
requirements makes no requests. The check runs before Cargo and never waits
for a release.

The guard reads static declarations in pyproject.toml (project, extras, build
and dependency groups), requirements and constraints files, public PyPI entries
in uv.lock and poetry.lock, and literal pip install commands in Dockerfiles and
GitHub Actions workflows. Paths, URLs, dynamic operands and explicit custom
indexes are skipped. External pip configuration and includes are not followed.
Names assumed public are sent to pypi.org. Keep private packages on explicit
sources. Every declared alternative is checked independently of local markers.

A project gets one Simple API request per push. At least one non-yanked wheel
or source distribution must match each new specifier. This checks publication.
It cannot establish platform compatibility or solve transitive constraints.
A registry error blocks the push with a separate diagnostic. For a release in
flight use `agent-wait pkg pypi name==version` before pushing again.

## Rust checks

The commit formatter runs `rustfmt` on changed Rust blobs with the edition from
the local Cargo manifest, including workspace inheritance. Install Rust with
the rustfmt and clippy components in the client. Missing tools block checks.

`pre_push.py` handles branch updates. It compares existing tips directly and
uses commits outside the remote-tracking refs for new branches. With no
tracking refs or an unavailable old object it checks all Rust inputs in the tip.
Tag pushes and deletions skip the build. Changes to Rust sources, Cargo manifests
or locks, Cargo config, rustfmt config or Rust toolchain files trigger checks.

The hook checks out the outgoing tree with a private index and asks Cargo to
locate the affected workspaces. It runs `cargo fmt --all --check` and
`cargo clippy --workspace --all-targets -- -D warnings` once per workspace,
adding `--locked` when a lockfile is tracked. Cargo build outputs persist under
the common Git directory in `agent-guards/target`. Cargo can execute build
scripts and fetch dependencies, so push only trusted code from these clients.
Local uncommitted files and generated inputs outside the snapshot are unavailable.
The repository's own pre-push hook receives the original arguments and input
after these checks pass.

### GitHub Actions queue on push

The guard reads the latest 100 Actions runs and considers push and pull request
runs from the destination repository. Tags and deletions skip admission.
It never dispatches a workflow or retries a push.

| Evidence | Decision |
| --- | --- |
| Queued work on a destination branch | Defer the whole push and link the existing run |
| Other branches queued with workers active | Warn and allow |
| Overdue queue with no active worker observed | Defer pushes across the repository and suggest local CI |
| Explicit billing failure on the latest completed PR workflow | Warn and offer local CI |
| Incomplete API data | Warn and allow unless queued work already establishes a reason to defer |

The guard checks jobs in running workflows and the oldest queued workflow.
It compares the oldest unassigned job with the queue limit shared with
`agent-wait` (15 minutes). The last successful run of the same workflow
extends that limit for matching runner labels. A matching worker that started
since the job was queued also rules out a stall. For a queued first attempt
without jobs, the guard uses the run creation time and considers all labels.
A stall can indicate runner scarcity or an outage. Only GitHub's billing
message establishes a billing block.

Worktrees share a locked snapshot per destination in the common Git directory
for 60 seconds, including failed lookups. A refresh allows eight API requests
within six seconds. Newly queued work and recovery can take one cache interval
to appear. Use `agent-wait run <run-id>` on an existing run and batch changes
locally. For a stall or billing block, run [local CI](tools.md#agent-ci).
Report gaps and obtain explicit approval before merging on local results.

### Integration rewrites on push

For a [queued PR](tools.md#integration-turns) whose turn has yet to arrive,
pre-push defers a non-fast-forward update when the new tree exactly
matches Git's clean merge of the old tip with the advanced base. The guard
checks the reserved base SHA and the local remote-tracking ref. It allows
substantive changes and skips rewrites it cannot establish from local
objects. Server-side branch updates do not run the local hook.

### Pylint on push

For added or modified Python files the hook runs local `pylint` once per
matching CI working directory in the outgoing snapshot. The deepest matching
directory wins. It checks the detected CI version first. Install the project
dependencies and Pylint in the active environment. Repositories without a
recognized Pylint step skip this check. Scope follows the working directory,
including its descendants. The hook uses discovered Pylint configuration and
does not replay workflow flags or shell commands. Pylint configuration can
load plugins, so only push trusted trees.

### Reusing full Python checks

Run full checks through the command waiter from the relevant project directory.
Use the same coverage sources as CI. For example, for a package called `app`:

```sh
agent-wait cmd -- pytest -n auto --dist=worksteal --strain --cov=app --cov-branch --cov-context=test --cov-fail-under=0
agent-wait cmd -- pysayme check --behaviour
```

Run each waiter in the background. The checkout must match the index before
and after the check, including untracked files outside Git's ignore rules.
A clean commit or staged changes work. The waiter recognizes these direct
commands, including optional quiet, verbose, coverage and xdist auto flags for
pytest. It skips shell wrappers, test selections and pytest with PYTEST_ADDOPTS.
Use full-suite pytest defaults in the project's own configuration.

The waiter stores a local verdict and log path under the common Git directory
in `agent-guards/checks`. Pre-push checks each outgoing branch tree against
the saved tree, tool executable, Python version, installed distribution versions
and relevant Python environment settings. A matching failed strain gate
or full PySayMe finding blocks the push. Rerun the full check successfully
to replace a failure on the same tree. Missing or stale results pass through.
External fixtures and changes to installed code without a version bump can
affect reproducibility. Full CI remains authoritative.

For each directory with `[tool.pysayme]` and no matching full pass, pre-push
scans changed Python files under the configured roots in the outgoing tree.
The partial check uses the PySayMe dependency cache and behaviour matching,
skips test tracing and reports only new matches. It shares a three-second
budget across all outgoing branches. Timeouts, missing tools and partial
findings are advisory. A subset can miss duplicates involving untouched
files. Only push trusted projects because behaviour matching runs code.

## hook_bypass_guard.py

Early feedback on a `Bash` command that would skip or replace the commit hooks;
the [git wrapper](#git_wrapperpy) and the
[reference-transaction hook](#ref_transactionpy) are the enforcement. Each
simple command is judged on its dequoted argv (`commits.segments()` and
`unwrap()`), so `--no-ve''rify` and `--no-ve\rify` are `--no-verify`. It
denies:

- `git <commit|merge|am|cherry-pick|revert|rebase|push|pull>` with
  `--no-verify` or an abbreviation git accepts, and `git commit -n` alone or
  clustered (`-nm`, `-anm`), found by parsing the commit's options, so `-m n`
  and `-mn` (a message of `n`) pass;
- `core.hooksPath` in a `git -c` or `--config-env` key, or written by
  `git config` (unsetting it below `--system` restores the system value and
  passes); a config key built by an expansion (`git config ${k}Path`);
- an alias, written with `git config alias.*` or given with `git -c alias.*=`,
  that skips the hooks, or a shell alias naming `--no-`, `no-veri` or
  `hooksPath`;
- an option built by an expansion next to `--no-` (`--no-ve$(echo r)ify`,
  `$(printf -- '--no-%sify' ver)`), and a variable assigned `--no-verify`;
- an assignment, `export` or `env` of `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM`
  or `GIT_CONFIG_NOSYSTEM`, of `GIT_CONFIG_PARAMETERS` or `GIT_CONFIG_KEY_<n>`
  naming `hooksPath`, or of a `GIT_CONFIG` variable whose name is an expansion;
- `hooksPath` in the arguments of any other command (`printf ... >> .git/config`,
  `tee`, `sed -i`), unless the command only reads text (`grep`, `rg`, `cat`,
  `head`, `less`, `find`, ...).

`bash|sh|zsh|dash|ksh -c` strings, `eval` and `xargs` arguments, and the body
of a heredoc fed to a shell (`bash <<EOF`, `cat <<EOF | sh`) are judged as
commands too. Any other heredoc is data: a message for `git commit -F -` may
say `--no-verify`. Read-only queries pass: `git config --get core.hooksPath`,
`git config --system core.hooksPath`, `grep hooksPath README.md`. A command
the shell lexer cannot parse is scanned as raw text for `--no-veri` and
`hooksPath`. The deny says the hooks are managed by the container and to fix
the reported problem instead.

## format_check.py

Enforces the formatting CI checks, at commit time rather than after a push.
Matches `git commit` in the `Bash` command, predicts what that commit would
record (see [commits.py](#commitspy)) and denies it if any file fails its
formatter; the [commit hooks](#commit-enforcement) runs the same check on what git
actually records:

| Suffix | Formatter |
| --- | --- |
| `.py`, `.pyi` | `black --check` |
| `.c`, `.cc`, `.cpp`, `.cxx`, `.c++`, `.cu`, `.h`, `.hh`, `.hpp`, `.hxx`, `.h++`, `.cuh`, `.ipp`, `.inl` | `clang-format --dry-run -Werror --style=file --fallback-style=LLVM` |

Content comes from the index, so a dirty worktree does not trigger a false
denial; `-a`/`--all` and a trailing pathspec switch the affected files to their
worktree content, matching what git would stage. Each file is piped to the
formatter under its own path (`--stdin-filename`/`--assume-filename`), so
`pyproject.toml` and `.clang-format` settings apply, falling back to LLVM style
where a project ships no `.clang-format`. The deny names each failure and the
command that fixes them all.

Before running `black` on a file, the check asks
[ci_versions.py](#ci_versionspy) which `black` version the repo's CI runs over
that path. When the local `black` is another version, or missing, that is the
file's failure and the fix is `pip install black==<version>`: formatting
differs between versions, so a pass from the wrong one proves nothing. Where
CI runs no `black` over the path the local one is used as is. A formatter
missing from `PATH` is itself a denial — per directive, install it rather than
skip the check. Unparseable commands,
non-`Bash` calls, paths outside a repo, unknown suffixes and commits whose
content cannot be predicted fall through to *allow*, for the hook to check.

## tool_version_guard.py

Enforces that `black` and `pylint` run locally at the version CI runs, so a
check that passes here passes in CI. Walks the `Bash` command with the same
parsing as the other guards (`cd`, `pushd`/`popd`, `env -C`, wrappers, command
lists) and finds each run of `black` or `pylint`, by name, by path or as
`python -m black|pylint`. Its operands are resolved against the cwd and cut
back to their nearest existing ancestor, so `pylint ./*.py` lands in its
directory; with no operand the cwd is the target. A directory target also
covers every directory inside it that CI runs the tool over, so `black .` at a
repo root is judged against each CI job's version.

For each target inside a git repo, [ci_versions.py](#ci_versionspy) gives CI's
version and the local one comes from the same command with `--version`. The
deny names each target, the local and CI versions, the workflow job and
install command they come from, and `pip install <tool>==<version>`. A run with
`--version` or `--help`, a run after the same command installs the tool, a
target outside a repo or outside every CI job's directories, and a directory
changed to through a shell expansion are allowed.

## ci_versions.py

Resolves the version of `black` or `pylint` a repo's CI runs over a
repo-relative path, from `.github/workflows/*.yml|*.yaml`:

- **Jobs.** Each step's commands are split with `commits.segments()` and
  `commits.unwrap()`. A step running the tool (`black`, `pylint`,
  `python -m ...`) covers its working directory: the step's
  `working-directory`, else the job's then the workflow's
  `defaults.run.working-directory`, else the root. The version is that of the
  job's latest install of the tool before the step. Among the steps covering a
  path the deepest directory wins; steps at the same depth that disagree are
  reported together, since no one local version matches both.
- **pip.** `pip`, `pip3`, `python -m pip`, `uv pip`, `uv tool` and `pipx`
  `install`, with requirement arguments, `-r` and `-c` files (nested files
  relative to their own), local projects (`.`, `-e .[dev]`, `path[extra]`:
  `[project]` dependencies and the named extras, self-references followed)
  and `--group` (`[dependency-groups]`, `include-group` followed). Specifiers
  are combined with `packaging`; a single `==` pin is the version, otherwise
  it is the newest release on PyPI the specifiers allow that is neither yanked
  nor a pre-release (unless a specifier asks for one).
- **apt.** `apt-get`/`apt install <tool>` on an `ubuntu-*` runner: the newest
  upstream version (epoch and Debian revision stripped) Launchpad publishes in
  that runner's Ubuntu series, `ubuntu-latest` read from the
  `actions/runner-images` README. `<tool>=<version>` is a pin. Other runners
  are not modelled and impose nothing.
- **Actions and pre-commit.** `psf/black@<ref>` takes `with.version` or a
  version ref (`stable` is the newest PyPI release) and covers `with.src`.
  `pre-commit/action` or `pre-commit run` covers the root at the `rev` of the
  `psf/black`, `psf/black-pre-commit-mirror` or `pylint-dev/pylint` (`PyCQA`)
  hooks in `.pre-commit-config.yaml`.

Lookups use a generic `agent-guards` User-Agent and are cached in
`$XDG_CACHE_HOME/agent-guards/ci_versions.json` (default `~/.cache`) for a
day; without the network a stale entry is used. With neither, the version is
unresolved and the check fails closed with a message saying so; workflow
parsing, lookups and local versions are memoized per process. A tool CI
installs in a way not modelled imposes nothing. Without `yaml` or `packaging`
importable, a repo with workflows fails closed with the apt install command.

    python3 guards/ci_versions.py [REPO]    # CI's version per tool and directory

## durable_comments.py

Enforces the directive that a comment states what the code does and the
invariant behind it, never a measurement or the story of how the code got here.
Matches `git commit` in the `Bash` command with the same prediction as
`format_check.py` (see [commits.py](#commitspy)), reconstructs the bytes that
commit would record, and denies it when a comment or docstring carries (the
[commit hooks](#commit-enforcement) runs the same check on what git records):

- a measured quantity — a number with a time, size, rate, power or throughput
  unit (`30ms`, `4 GiB`, `900 Mbps`),
- a speedup or ratio beside what it compares (`3x faster`, `4 times slower`);
  a bare `1x` names a standard, so it passes,
- a percentage claim (`40% faster`, `reduced by 10%`),
- a date,
- the story of an earlier version (`used to return`, `the old design`,
  `previously ... now`); the purpose sense of `used to` passes,
- a note about the author's process (`turns out`, `after trying`, `for now`),
- a number beside a reporting word (`measured`, `benchmark`, `latency`, `p99`).

Comments and docstrings are located by lexing each file with `pygments`, so
every language it recognises is covered. Preprocessor lines and shebangs are
code it happens to tag as comment and are skipped, as are prose suffixes
(`.md`, `.rst`, `.txt`) and any file it has no lexer for.

Spans that name something rather than measure it are blanked before the rules
run: backticked symbols, URLs, `#123` issue references, version numbers and
standards references (`RFC 2119`, `ISO 8601`). A backticked span is kept when it
hides a quantity, so quoting does not launder one, and a licence or copyright
header is exempt in full. The deny names each comment, what it records and
where to move it — a measurement to docs, a change story to the commit message.

The same code surveys paths given as arguments, which is how CI checks the
tracked tree (`.github/workflows/ci.yml`):

    python3 guards/durable_comments.py $(git ls-files)           # exit 1 on a finding
    python3 guards/durable_comments.py $(git ls-files) --list    # report, exit 0

## worktree_guard.py

Enforces that a git worktree lives inside the repo it belongs to, so branches
stay beside their checkout instead of scattering across the shared filesystem.
Walks the `Bash` command with the same parsing as the commit guards (`cd`,
`pushd`/`popd`, `git -C`, wrappers, command lists and newlines) and finds each
`git worktree add <path>` and
`git worktree move <worktree> <new-path>`, skipping the options that take a
value (`-b`, `-B`, `--reason`) and honouring `--`. The target is resolved the
way git would -- against the cwd after any `-C` -- then through `realpath`, so
neither `..` nor a symlink escapes.

The session repo is the one holding the [project directory](#payloads), and
each repo is identified by its main worktree, so a
session started in a linked worktree may still create siblings within the same
repo. A command operating on the session repo, or on a directory that is not a
repo, must place its worktree inside the session repo. A command operating on
another repo must place its worktree inside that repo's main worktree, which
must be under `/scratch` (or, for a throwaway repo, under the temp directory,
`$TMPDIR` or `/tmp`), and never inside the session repo -- so another repo
nested in the session repo gets no worktrees. A session started outside any
repo is unconstrained. The deny names each offending command, its target and
where it belongs, `<repo>/.claude/worktrees/<branch>`, which must be gitignored
-- this repo ignores `/.claude/worktrees/`. A worktree whose repo or path comes
from a shell expansion is denied, since where it lands cannot be checked and no
git hook covers worktrees.

## docker_mount_guard.py

Enforces that a container bind mount never creates a directory on the shared
filesystem. The Docker daemon creates a missing `-v`/`--volume` source as root,
which leaves a stray root-owned directory outside any repo. Walks the `Bash`
command with the same parsing as the other guards (`cd`, command lists,
wrappers such as `sudo`) and finds each `docker run`, `docker create`, `docker container run` and
`docker container create`, skipping docker's global options (`-H`, `--context`,
`--config`, `--log-level`, the TLS options, ...). The `run`/`create` options are
parsed up to the image, so arguments to the container's own command are never
inspected; options taking a value consume it, short flags may be clustered
(`-itv src:dst`), and `--` ends the options.

The source of each `-v`/`--volume` value is the text before its first `:`. It is
a host path only when it starts with `/`, `~`, `./` or `../`, or is `.` or `..`;
anything else is a named volume, a value with no `:` is an anonymous volume, and
a source holding an unexpanded `$` is skipped. Host paths are resolved against
the cwd and through `realpath`, so a symlink to a missing target counts as
missing. Only sources under `/scratch` are checked: other host paths, such as
`/local`, live on the Docker host and are not visible in this container.
`--mount type=bind,...` is not checked, because it fails on a missing source
instead of creating it. The guard applies whether or not the session is in a
repo.

The deny lists each missing source and says to create it first inside a
gitignored directory of the repo being worked in, never as a new directory
elsewhere under `/scratch`, or to use `--mount type=bind,...`.

## build_guard.py

Enforces that a session handed a buildx builder builds its images on it, not
on the Docker daemon of the host it runs on. The guard is active only while
`AGENT_BUILDER_NAME` is set and not empty: that is the name
[`fleet/builder.py`](fleet.md#remote-builder) passes in with the builder's
definition, and it is the required builder. The session's default builder
stays its host's daemon, so a build that selects nothing runs there.

It walks the `Bash` command as `docker_mount_guard.py` does and judges
`docker build`, `docker image build`, `docker builder build`,
`docker buildx build` (`b`), `docker buildx bake` (`f`), `docker compose build`,
`docker compose up --build` and `create --build`, and the same under
`docker-compose`, past docker's global options and the options of `buildx` and
`compose` before their subcommand.

A build runs on the builder buildx resolves for it: the last `--builder`,
else `BUILDX_BUILDER`, else the current builder. Every one of those commands
resolves it that way; `docker compose up` and `create` take no `--builder`. So
a build must carry `--builder <required>`, or have `BUILDX_BUILDER=<required>`
as a prefix on the command or in the session's environment, a prefix winning
over the environment and `--builder` over both. The guard denies:

- a build that selects no builder, giving the command with the
  `BUILDX_BUILDER=<required>` prefix;
- a build that selects another builder;
- `DOCKER_BUILDKIT=0`, as a prefix or in the session's environment, on any of
  them but `docker buildx`, which ignores it: it builds with the daemon's
  legacy builder;
- a change to the required builder: `docker buildx use`;
  `docker buildx create` with `--use` or with `--name` of the required
  builder; `docker buildx rm` or `stop` naming the required builder by
  argument, by `--builder`, or by naming none (`docker builder` is the same
  command).

`--help`, `docker buildx bake --print` and `docker compose build --print`
reach no builder and pass. `$AGENT_BUILDER_NAME` and `${AGENT_BUILDER_NAME}`
are read as the name; any other unexpanded value is another builder. Docker's
`--context`, `-H`, `DOCKER_CONTEXT` and `DOCKER_HOST` are not judged: a builder
selected by name is the same builder under any of them.

Where a result goes is a site's choice. Only with `AGENT_BUILD_REGISTRY` set
(a `host[:port]`), the guard also denies:

- a result that is an image and is not pushed: `--load`; an `--output`/`-o` of
  `type=docker`, `type=oci`, or `type=image` without `push=true`; no `--push`
  and no output at all, which includes `docker compose up --build`. `--push`,
  `type=registry` (with any attribute, such as
  `--output type=registry,registry.insecure=true`, the form a multi-platform
  push to a plain-HTTP registry takes) and `type=image,push=true` are pushed;
  `type=local`, `type=tar`, `type=cacheonly` and a bare `-o <dir>` make no
  image and pass, as do `--check`, `--print` and a `--call` other than `build`.
  For bake, `--set <target>.output=...` counts as an output; outputs written
  in a bake or compose file are not read, so those commands need `--push`;
- a reference outside the registry: each `-t`/`--tag`, each `name=` of a
  pushing output and each bake `--set <target>.tags=...` must start with
  `<registry>/`. `$AGENT_BUILD_REGISTRY` is read as the registry; a value
  holding any other unexpanded `$` or a backtick is not judged.

Not seen: a build inside `bash -c`, `ssh <host> '...'` (another machine's
daemon and builders) or a script, an `export` of these variables on an earlier
line (the build after it is denied as selecting nothing), an environment
`sudo` resets, `docker compose run --build`, the build `docker compose up`
does for a missing image, and tags written in a bake or compose file. The deny
lists each reason and the forms to use.

## wait_guard.py

Enforces that a session never hand-rolls a wait or a check of external state:
anything it waits on outside its own shell goes through a waiter, `agent-wait
<kind>` (see [tools.md](tools.md#agent-wait)). What each waiter replaces comes
from the waiter registry in `policy.json` (see
[clients.md](clients.md#waiter-registry)), read through `waiters.py`, and every
deny names the replacement invocation from the registry.

| Rule | Source | Replacement |
| --- | --- | --- |
| a waiter's `replaces` pattern: `gh pr merge` (but not `--disable-auto`), `gh pr ... --watch`, `gh run watch`, any `gh ... --watch`, `watch`; `pgrep -f`, `pkill -f` or `ps` inside any loop (they match the shell running the loop) | `waiters[].replaces` | that waiter |
| a PID lookup by pattern -- `pgrep -f`, `pkill -f`, `pidof`, `ps` -- anywhere in a call that also waits on a PID (`tail --pid`, `waitpid`, `wait`, `kill -0`, `agent-wait pid`, a `/proc/...` test): the lookup matches the calling shell, and a `\|\| echo 1` fallback waits on PID 1 forever | `waiters[].replaces` with `with: pid_waits`, `waiting.pid_waits` | capture `$!` at launch; `agent-wait pid`; for a process the harness started in the background, its completion notification |
| a wait on a waiter: a PID wait, or `agent-wait cmd`, in a call that also names `agent-wait` or `pr-wait` other than as that `agent-wait pid`/`cmd` itself or as `agent-wait list`/`stop`/`--help` (`agent-wait pr 5 & wait $!`, `tail --pid=$(pgrep -f pr-wait)`, `agent-wait cmd -- pr-wait 5`) | `waiting.watchers` | the waiter's completion notification; `agent-wait list` |
| a probe (`gh pr`/`run`/`issue`/`release`/`api`, `curl`, `wget`, `docker manifest`/`pull`, `skopeo`, `crane`, `pip index`/`download`/`install`, `npm view`/`info`, `git ls-remote`/`fetch`, `pgrep`, `ps`) inside a polling loop; a probe's `match` regex picks the waiter from the arguments (`gh pr view --json reviews` names `review`, `gh api .../issues/N/comments` names `issue`) | `waiting.probes` | the probe's waiter, filled in from the command when its `suggest` fields are present (`agent-wait issue 5 --until closed`) |
| a fixed `sleep` of at least `waiting.sleep_seconds` (units `s`/`m`/`h`/`d` and `infinity` understood) followed later in the call by a probe, outside any loop | `waiting.probes`, `waiting.sleep_seconds` | the probe's waiter |
| a state-changing command (`git push`/`commit`/`merge`/`rebase`, `gh pr create`/`merge`, `gh release create`, `docker push`, `twine upload`, `uv publish`, `npm publish`, `cargo publish`) piped (`\|` or `\|&`) straight into `head`, `tail`, `grep`, `sed` or `awk` while `pipefail` is off | `waiting.state_changing`, `waiting.filters` | run it unpiped, `set -o pipefail` first, or `agent-wait cmd -- ...` |
| Claude only: `agent-wait` or `pr-wait` (other than `list`, `stop`, `-h`/`--help`) in a Bash call without `run_in_background` | payload shape, `waiting.watchers.except` | set `run_in_background` |
| a `while`/`until` loop, or a `for ((...))` with an empty header, that sleeps, not under `timeout` and not bounded by a numeric test (`-lt`, `-le`, `-gt`, `-ge`) | fixed | `timeout <s> bash -c 'until <cond>; do sleep 5; done'` for a local condition |
| `inotifywait` on a path under `/scratch` | fixed | a bounded poll: NFS inotify misses changes made from other hosts |

Commands are matched after `commits.unwrap()` strips wrappers (`timeout`,
`env`, `nice`, `nohup`, `setsid`, `stdbuf`, `sudo`, `command`, `exec`, `time`,
leading `VAR=value`), by the basename of the command and its leading
positional words, skipping the option values `waiting.value_options` lists per
command (so `gh -R o/r run watch 5` matches `gh run watch`). A flag such as
`-f` also matches inside a cluster (`pgrep -af`). The first matching pattern in
registry order wins, so `gh pr checks --watch` names `pr`, not the generic
`gh ... --watch` of `run`.

A loop is the text between `while`/`until`/`for` and its `done`, nested loops
included; `watch <cmd>` counts as a loop around its command. A polling loop is a
`while`, `until`, `watch` or C-style `for ((...))` loop, or any `for` loop whose
body sleeps; a `for` over a word list that does not sleep, and a `while read`
loop, run a finite batch, so a probe inside one is allowed unless an enclosing
loop polls. `pipefail` is tracked through the call: `set -o pipefail` (or a
cluster ending in `o`, as `set -euo pipefail`) turns it on, `set +o pipefail`
off, and `bash -o pipefail -c` starts its script with it on. `bash|sh|zsh -c
SCRIPT` is scanned as a nested command, bounded when a `timeout` wraps it.
Heredoc bodies are data and are not scanned. The Claude rule recognises a
Claude Code payload by its `transcript_path` and the absence of Codex's
`turn_id`; Codex and opencode payloads carry no background flag, so the rule
does not apply to them. It is a token scanner, not a shell interpreter: an
unparseable command is allowed.

Real commands it denies, and the replacement:

| Command | Denied as | Use |
| --- | --- | --- |
| `gh pr merge 38 --squash --delete-branch 2>&1 \| tail -1; git worktree remove ...` | `gh pr merge`; `gh pr merge` piped into `tail` | `agent-wait pr 38 --merge` |
| `timeout 900 gh run watch 5055... --exit-status >/dev/null && echo release` | `gh run watch` | `agent-wait run 5055...` or `agent-wait run release.yml@main` |
| `sleep 60; curl -s https://pypi.org/pypi/awhbitahl/0.8.7/json \| head -c 300` | `sleep` then `curl` | `agent-wait pkg pypi awhbitahl==0.8.7` |
| `git push -q origin b 2>&1 \| tail -1; git ls-remote origin b` | `git push` piped into `tail` | `git push -q origin b` |
| `timeout 3000 tail --pid=$(pgrep -nf "pr-wait 46 --merge" \|\| echo 1) -f /dev/null` | `pgrep -f` feeding a PID wait; a wait on a waiter | the background `pr-wait`'s own completion notification |
| `while ! gh issue view 5 --json state \| grep -q CLOSED; do sleep 30; done` | `gh issue` polled; unbounded loop | `agent-wait issue 5 --until closed` |

Allowed, for contrast: `gh pr view`, `gh issue view 5`, `gh pr create`, `gh
run view`, `gh run list`, `git push -q`, `sleep 30` with no later probe, a
lone `curl`, a lone `pgrep -f`, `set -o pipefail; git push 2>&1 | tail -1`,
`PID=$!; tail --pid=$PID -f /dev/null`, `agent-wait pid 1234`, `agent-wait
list` (in the foreground too) and `agent-wait ...` started in the background. `tools/mine_commands.py` (see [tools.md](tools.md)) replays real
session logs through the guard to find misses and false denials.

## waiters.py

Shared module, installed beside the guards, that loads the registry from the
first of `$AGENT_GUARDS_POLICY`, `policy.json` beside the module (the installed
`/usr/local/lib/agent-guards/policy.json`) and the checkout's root
`policy.json`. `check(policy)` validates the `waiters` and `waiting` sections
and is what `render.py` runs; `Registry` matches parsed commands
(`replaced()`, which yields every matching pattern so the guard takes the
first whose `loop` and `with` context holds; `probe()`; `in_group()`;
`watcher()`; `state_changing()`), fills a probe's concrete suggestion
(`suggestion()`), writes deny messages (`message()`) and the directives table
(`table()`). `agent-wait --help` and its
tests read the same registry.

## worktree_prune.py

Removes local branches, and the linked worktrees holding them, whose work is
already merged upstream, so finished worktrees do not accumulate across
sessions. Runs on SessionStart with the `startup` matcher, on the repo holding
the [project directory](#payloads); outside a repo it exits silently.

1. The default branch is the target of `origin/HEAD`, else `main`. With an
   `origin` remote it runs `git fetch --prune origin` and judges branches
   against `origin/<default>`; without one, against the local `<default>`.
2. The local default branch is fast-forwarded to `origin/<default>`: by
   `git merge --ff-only` in the worktree that has it checked out, else by a
   compare-and-swap `git update-ref`. A local branch that is ahead or has
   diverged, or a checkout whose local changes block the merge, is reported
   and left alone.
3. Every other local branch counts as merged when its tip is an ancestor of
   the reference, or when the reference holds its net change as a
   patch-equivalent commit (a squash merge, found with `git commit-tree` and
   `git cherry`). Kept regardless: a branch whose reflog shows it never
   advanced since creation, one checked out in a locked worktree, and one
   checked out in the session's worktree or the main worktree.
4. A merged branch's linked worktree is removed with
   `git worktree remove --force --force`, which discards untracked and ignored
   files; a directory that survives (a worktree with submodules) is deleted
   and the worktree record pruned. The branch is then deleted with
   `git branch -D`, and `git worktree prune` runs once at the end. Nothing on
   the remote is touched.

git runs with `GIT_TERMINAL_PROMPT=0`, ssh in batch mode and a per-command
timeout, so an unreachable remote cannot stall startup; a failed step is
reported and skipped, and the hook always exits 0. Each branch is logged to
stderr as `[i/n] branch: action` while it is processed, and a summary --
the default branch's update, each removal, each kept branch with its reason --
goes to stdout, which Claude Code shows to the session as context.

## commits.py

Shared parsing rather than a guard of its own: every guard imports it.

- `segments(command)` splits a command into simple commands on `&&`, `||`,
  `;`, `|`, `&`, parentheses and unquoted newlines; a `\`-newline joins lines,
  a `#` comment ends at its line, and heredoc bodies are dropped as data
  (`heredocs=True` keeps them as commands).
  `chain(command)` yields the same commands with the separator ending each,
  and `is_pipe(separator)` says whether it pipes into the next (`|`, `|&`).
- `shell_script(args)` returns the `SCRIPT` of `bash -c SCRIPT`, skipping long
  options and the value of `-o`/`+o` (alone or ending a cluster).
- `unwrap(segment)` returns the command really run, past leading keywords
  (`if`, `then`, `do`, `!`...), `NAME=value` assignments and wrappers with their
  options (`env`, `command`, `exec`, `nohup`, `nice`, `timeout`, `time`,
  `stdbuf`, `sudo`, `setsid`), with the wrappers' names, the directories
  `env -C`/`sudo -D` change to, and the assignments. `command -v` is a query,
  not a wrapper.
- `commands(event, strict)` walks a `Bash` payload through `cd`, `pushd` and
  `popd`, yielding each simple command with its cwd (with `strict=True`, `None`
  after a directory change `follow()` cannot know: a target holding `$` or a
  backtick, one relative to an unknown directory, or an unknown stack entry).
- `git_invocation(segment, cwd)` finds git past wrappers, `-C` and the other
  global options, and reports whether `--git-dir`, `--work-tree` or a
  `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE`/`GIT_COMMON_DIR` assignment points
  it elsewhere; `commit_args(args)` parses `git commit` options into `-a`, the
  pathspec, `-n`/`--no-verify` and the `-m` messages.
- `committed(event, wanted)` predicts what each `git commit` in the payload
  would record — index content, or worktree content under `-a`/`--all` and a
  trailing pathspec — and returns it as bytes. It predicts only the simple
  case, a commit of what is already staged or already in the worktree, and
  skips (leaving it to the [commit hooks](#commit-enforcement)) a commit:
  - whose directory is unknown (a shell expansion),
  - with git pointed at another repo, index or worktree,
  - after an earlier command in the same payload that changes that repo's index
    or worktree (`git add`, `rm`, `mv`, `restore`, `reset`, `checkout`,
    `switch`, `stash`, `apply`, `am`, `cherry-pick`, `merge`, `rebase`,
    `commit`, `revert`, `pull`, `clean` and the index plumbing), or a git
    mutation in an unknown directory,
  - reading the worktree (`-a`, pathspec) after any earlier command that is not
    known to leave files alone,
  - run inside `bash -c`, `sh -c`, `eval`, `xargs` or a script, which are not
    parsed at all.
- `deny_found(found, explain)` prints the deny for a non-empty finding list and is
  the `main()` of `wait_guard.py`, `docker_mount_guard.py` and `build_guard.py`;
  `running(segment, name)` is the unwrapped command when it runs `name`;
  `docker_call(segment)` finds docker past wrappers and its global options
  (`leading_options()` is the walk), for both docker guards;
  `judge(contents, wanted, collect, explain)` is the shape of every commit
  check, shared by the guards and `pre_commit.py`; `deny_commits(wanted,
  verdict)` is the whole body of a commit guard; `toplevel()`,
  `commit_contents()`, `bash_command()`, `contains()` and `deny()` are the
  helpers around them.
- `verify_skip(sub, args)` returns the option by which a git subcommand skips a
  hook (`--no-verify`, an abbreviation, `commit -n`); `config_change(args)`
  parses a `git config` invocation into the write it makes (`set`, `unset` or
  `other`, with key, value, scope and file), or `None` for a read;
  `config_key()` canonicalises a key; `own_hook(name, cwd)` finds the repo's own
  hook a system `core.hooksPath` hides; `GIT` is `/usr/bin/git`, which every
  guard and hook runs.

`project_dir(event)` returns the [project directory](#payloads), and
`parse_patch(text)` returns a `PatchFile(action, path, fragments)` per file of
an `apply_patch` text (`add`/`update`/`delete`; `path` is the `Move to`
destination when present; `fragments` is the new file for `add` and each hunk's
new side for `update`), or `[]` when the patch is malformed. The image installs
it at `/usr/local/lib/agent-guards/commits.py`, beside the guards and keeping
its module name: that directory is the script directory, so it is on
`sys.path` when a guard or `pre_commit.py` runs.

## Testing

    cd guards
    pytest -n auto --dist=worksteal --cov=min_comments --cov=format_check --cov=commits \
        --cov=durable_comments --cov=worktree_guard --cov=worktree_prune \
        --cov=docker_mount_guard --cov=build_guard \
        --cov=wait_guard --cov=precision_check --cov=precision_audit --cov=pre_commit \
        --cov=pre_merge_commit --cov=ref_transaction --cov=git_wrapper \
        --cov=hook_bypass_guard --cov=waiters --cov=ci_versions \
        --cov=pytest_policy --cov=tool_policy --cov=tool_inputs --cov=tool_version_guard --cov-fail-under=85

`black --check .` and `pylint` also run in CI (`.github/workflows/ci.yml`).

## Pytest in CI

For each outgoing branch tip, pre-push checks GitHub Actions run steps for
`pytest -n auto --dist=worksteal`. Install pytest-xdist and set the flags
in the command, `PYTEST_ADDOPTS` or pytest configuration. Explicit worker
counts also work. Command-line options override project defaults.

The check covers direct calls, Python modules, uv and Poetry runs and
Docker commands. It reads the committed workflow and configuration without
executing them. It cannot resolve generated commands, external actions or
test scripts called indirectly. Collection, help, version queries and
explicit serial runs (`-n 0` or `-p no:xdist`) are exempt. Local pytest
commands remain unrestricted.

Missing work stealing produces a warning and allows the push. To silence
the warning, set `AGENT_GUARDS_WORKSTEAL_EXEMPT` to a nonempty reason in
the step, job or workflow environment. The closest setting wins. An empty
or omitted reason at the step level clears or inherits a job setting,
respectively. Prefer the narrowest scope that covers the exception.

```yaml
- name: Group tests sharing expensive fixtures
  env:
    AGENT_GUARDS_WORKSTEAL_EXEMPT: loadgroup keeps shared fixtures on one worker
  run: pytest -n auto --dist=loadgroup
```

## Restricted tools

The shell hook refuses recognized installations and invocations before they
run. Pre-push checks added uses in changed Python files, dependency declarations,
lockfiles, Dockerfiles and GitHub Actions run steps against the outgoing Git
objects. Removing a restricted dependency is allowed.

Use `pip install jennings` for the 6502/6510 MPU and assembler. For disassembly,
install `dejennings` and run `dejennings dis game.prg`. See the
[migration guide](https://github.com/anarkiwi/jennings/blob/main/docs/migrating-from-py65.md)
for API differences.

### Approvals

Request explicit user approval with the repository, use case, and minimum
scope. Record it in `restricted_tools.<tool>.approvals` in the shared
`policy.json`, release agent-guards and update the wrapper pins. The
installed policy controls decisions. A project file or shell variable
cannot grant an exception. Remove expired exceptions through the same
release process.

Each key is a lowercase GitHub owner/repository. The shell hook uses the
project's origin push URL and pre-push uses the push destination. A reason
is required. For example, this approval permits the root project's optional
`dev` extra and imports in one test file.

```json
{
  "anarkiwi/awhbitahl": {
    "reason": "Check stored values against an independent emulator.",
    "dev_extra": true,
    "imports": ["tests/test_facts_stored.py"]
  }
}
```

Install approved development dependencies with `pip install -e '.[dev]'`.
Direct installs and runtime dependencies remain restricted. An explicit
`allow` list can grant broader repository access by operation
(`packages`, `modules`, `commands`, `apt`).

### Adding a rule

Under `restricted_tools`, specify canonical Python distribution names in
`packages`, top-level import names in `modules`, executable basenames in
`commands`, and Debian package names in `apt`. Supply a `redirect` with
actionable alternatives. Add tests for the blocked invocation and allowed
replacement.

The checks are static. They do not resolve arbitrary generated code,
transitive installations absent from scanned locks, or commands issued
outside guarded tools. Git remotes identify projects by configuration.
The hooks do not authenticate repository ownership or isolate processes.

## Precision checks

The Git hooks compare Python blobs with Gateburner 0.11.0. Install the
package on the hook interpreter's search path when building clients. The
system hooks use the copy alongside the guards, independent of the session
virtual environment. Install it in the development environment to run tests.

Each file can retain existing findings up to their count in its parent.
Merges take the maximum count per fingerprint across parents. Git paths,
enclosing scopes and expressions matter. Formatting and line shifts do not.
Moving a file to a new path checks it as new code. The pre-push check uses
the outgoing branch baseline. Large reference transactions use the same
net-change limit as the other commit checks.

Set dtypes at allocation and transfer, including temporary buffers. Use
single-precision numerical routines where appropriate. Comparisons and
annotations can inspect a double dtype. Missing analysis or unparseable new
source blocks the change. A broken parent provides no inherited allowance.
The static Python check cannot establish runtime promotion or compiled
kernel precision. No inline suppression is supported.

To require a runtime audit, configure the root `pyproject.toml`.

```toml
[tool.gateburner]
audit_paths = ["src/dsp", "src/receiver.py"]
audit_tests = ["tests/test_precision.py::test_cpu"]
audit_cuda_tests = ["tests/test_precision.py::test_cuda"]
```

Use literal repository-relative files or directories for `audit_paths`
and pytest targets for `audit_tests`. Omit `audit_cuda_tests` for CPU-only
projects. Select sources that the tests import and exercise. Listing a test
as a target makes changes to it trigger the audit. Use `audit_paths`
to select sources for instrumentation. Gateburner also runs configured
CUDA targets when NVIDIA device nodes are present.

A change to any listed path, test file or the root `pyproject.toml`
triggers `python -I -m gateburner audit` once per outgoing tip. Moves and
deletions count. The hook checks out that tip with a private Git index.
Activate the project's environment with Gateburner 0.11.0 or later, pytest
and the test dependencies on `PATH`. The hook clears `PYTHONPATH`,
`PYTEST_ADDOPTS` and `PYTEST_PLUGINS`. Missing tools, a failing audit or
removing the audit configuration block the push.

Audit tests execute project code with the agent's permissions. Review
untrusted changes before pushing. Runtime checks cover only executed
operations. Run `python -I -m gateburner audit --cuda` on GPU workers to
require evidence of CUDA execution.
