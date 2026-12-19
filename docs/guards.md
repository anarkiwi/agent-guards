# Guards

Agent hooks under `guards/`. Most are PreToolUse guards: each reads a hook
payload (`tool_name`, `cwd`, `tool_input`) on stdin and, on a violation,
prints a `deny` decision (`hookSpecificOutput.permissionDecision`) on stdout;
silence (exit 0, no output) allows the call. `worktree_prune.py` is a
SessionStart hook that tidies merged branches before the session begins, and
`pre_commit.py` is a git pre-commit hook (see [Commit hook](#commit-hook)).

Guards run on the system `python3`, pinned by shebang so a session's activated
venv does not shadow it; `pygments`, their only third-party dependency, comes
from apt as `python3-pygments`. `commits.py` is shared parsing imported by the
guards, so it is installed beside them under its module name.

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

## Commit hook

The formatting and comment checks run in two layers:

1. **git pre-commit hook (authoritative).** `pre_commit.py`, installed with a
   shim at `/usr/local/lib/agent-guards/git-hooks/pre-commit`, which each client
   enables with `git config --system core.hooksPath
   /usr/local/lib/agent-guards/git-hooks`. git runs it in the worktree root for
   every commit however the commit was started -- a `bash -c` string, a script,
   `xargs`, a wrapper, a multi-line command, a `git add` in the same call. It
   reads every staged file from the index git hands it (`GIT_INDEX_FILE`, so
   `commit -a` and `commit <pathspec>` see exactly what they record), runs the
   `format_check.py` and `durable_comments.py` checks, prints their reasons to
   stderr and exits 1 on any finding. A missing formatter fails the commit with
   an install message. With nothing staged it skips its own checks. It then runs
   the repo's own `$(git rev-parse --git-common-dir)/hooks/pre-commit`, when that
   is executable, with the same arguments and stdin and returns its status, so a
   repo's hook still runs although the system `core.hooksPath` hides it.
2. **PreToolUse guards (early feedback).** `format_check.py` and
   `durable_comments.py` predict a commit's content from the `Bash` command and
   deny it before it runs, only where that prediction is sure (see
   [commits.py](#commitspy)); anything else is left to the hook, so they never
   deny a commit the hook would accept.

`hook_bypass_guard.py` denies the commands that would skip or replace the hook.
Not covered: plumbing that writes commits without hooks (`git commit-tree`,
`git update-ref`), a repo whose own local `core.hooksPath` (husky and the like)
overrides the system one, and `--no-verify` used outside the guarded shell,
such as in a script written to disk and then run.

## hook_bypass_guard.py

Denies a `Bash` command that would skip or replace the commit hooks:

- `--no-verify`, or any abbreviation git accepts (`--no-veri`...), anywhere in
  the text, unless every occurrence is inside a `git commit -m`/`--message`
  value, so a message may still mention it;
- `git commit -n`, alone or clustered (`-nm`, `-anm`), found by parsing the
  commit's options, so `-m n` and `-mn` (a message of `n`) pass;
- `hooksPath` in any case anywhere in the text (`git -c core.hooksPath=...`,
  `git config`, `GIT_CONFIG_KEY_*`, a hand-edited config file);
- any mention of `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM` or
  `GIT_CONFIG_NOSYSTEM`.

The raw text is scanned as well as the parsed commands, and heredoc bodies,
`bash|sh|zsh|dash|ksh -c` strings, `eval` and `xargs` arguments are parsed as
commands too, so none of them hides a bypass. A message held in a heredoc
counts as a message. The cost of the raw scan: any other mention of these
strings, such as `npm --no-verify` or `git config --get core.hooksPath`, is
denied too. The deny says the hooks are managed by the container and to fix the
reported problem instead.

## format_check.py

Enforces the formatting CI checks, at commit time rather than after a push.
Matches `git commit` in the `Bash` command, predicts what that commit would
record (see [commits.py](#commitspy)) and denies it if any file fails its
formatter; the [commit hook](#commit-hook) runs the same check on what git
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

Both formatters are installed from apt in the image, and CI installs the same
packages so the two agree. A formatter missing from `PATH` is itself a denial —
per directive, install it rather than skip the check. Unparseable commands,
non-`Bash` calls, paths outside a repo, unknown suffixes and commits whose
content cannot be predicted fall through to *allow*, for the hook to check.

## durable_comments.py

Enforces the directive that a comment states what the code does and the
invariant behind it, never a measurement or the story of how the code got here.
Matches `git commit` in the `Bash` command with the same prediction as
`format_check.py` (see [commits.py](#commitspy)), reconstructs the bytes that
commit would record, and denies it when a comment or docstring carries (the
[commit hook](#commit-hook) runs the same check on what git records):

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
must be under `/scratch`, and never inside the session repo -- so another repo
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

## wait_guard.py

Denies a hand-written wait that can hang, naming the replacement for each:

| Pattern | Why | Replacement |
| --- | --- | --- |
| `pgrep -f`, `pkill -f` or any `ps` inside a loop | the pattern is also in the command line of the shell running the loop, so it matches itself | capture `$!`, then `tail --pid=$PID -f /dev/null` or `waitpid $PID`; or `run_in_background` |
| `gh pr`, `gh run` or `gh api` inside a polling loop; `gh pr checks --watch` anywhere | misses merge conflicts, so it can wait forever, and multiplies watchers | `pr-wait <PR> [--merge]` (see [tools.md](tools.md)) |
| a `while`/`until` loop, or a `for ((...))` with an empty header, that sleeps, not under `timeout` and not bounded by a numeric test (`-lt`, `-le`, `-gt`, `-ge`) | no deadline | `timeout <s> bash -c 'until <cond>; do sleep 5; done'` |
| `inotifywait` on a path under `/scratch` | NFS: inotify misses changes made from other hosts | a bounded poll |

A loop is the text between `while`/`until`/`for` and its `done`, nested loops
included; `watch <cmd>` counts as a loop around its command. A polling loop is a
`while`, `until`, `watch` or C-style `for ((...))` loop, or any `for` loop whose
body sleeps; a `for` over a word list that does not sleep runs a finite batch,
so `gh` inside it is allowed unless an enclosing loop polls. The `pgrep`/`ps`
rule applies inside any loop, since the self-match does not depend on polling. Wrappers (`timeout`,
`env`, `nice`, `nohup`, `setsid`, `stdbuf`, `sudo`, `command`, `exec`, `time`,
leading `VAR=value`) are skipped with `commits.unwrap()` to find the real command, and `bash|sh|zsh -c SCRIPT` is scanned as a
nested command, bounded when a `timeout` wraps it. Heredoc bodies are data and
are not scanned. It is a token scanner, not a shell interpreter: an unparseable
command is allowed.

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
  skips (leaving it to the [commit hook](#commit-hook)) a commit:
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
- `judge(contents, wanted, collect, explain)` is the shape of every commit
  check, shared by the guards and `pre_commit.py`; `deny_commits(wanted,
  verdict)` is the whole body of a commit guard; `toplevel()`,
  `commit_contents()`, `bash_command()`, `contains()` and `deny()` are the
  helpers around them.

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
    pytest -n auto --cov=min_comments --cov=format_check --cov=commits \
        --cov=durable_comments --cov=worktree_guard --cov=worktree_prune \
        --cov=docker_mount_guard --cov=wait_guard --cov=pre_commit \
        --cov=hook_bypass_guard --cov-fail-under=85

`black --check .` and `pylint` also run in CI (`.github/workflows/ci.yml`).
