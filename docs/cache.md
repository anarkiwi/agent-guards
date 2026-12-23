# Shared build caches

Run a build from a trusted worktree with the installed helper. It passes the
argument vector directly to the command and preserves its exit status.

```sh
cache=/usr/local/lib/agent-guards/agent_cache.py
python3 "$cache" -- cargo build --locked
python3 "$cache" -- uv sync --locked
python3 "$cache" -- cmake -S . -B build
python3 "$cache" -- sh -c 'cargo test >"$AGENT_TMPDIR/test.log" 2>&1'
```

The helper uses `agent-guards/cache` under the common Git directory. Linked
worktrees share dependencies and compiler caches. Cargo targets, virtual
environments and CMake build trees keep their own locations. Keep these local
to each worktree and gitignored.

* Cargo downloads use `cargo/`. If `~/.cargo` contains configuration or
  credentials, Cargo retains its default home to preserve registry settings.
* uv uses `uv/` and requests copy-on-write clones. On filesystems without
  cloning, copies keep edits in one environment from affecting another.
* With [sccache](https://github.com/mozilla/sccache#usage) installed, Rust
  and CMake C/C++ builds use it as a compiler launcher. Configure a fresh
  CMake build tree for launcher changes. Use a version supporting Linux
  abstract sockets. Each user and cache path has its own server address.

Existing cache, launcher, link mode and server environment settings take
precedence. The helper runs inside the current environment. For container
builds, ensure that the common Git directory is accessible there before use.
Keep repository caches within a single trust boundary.

`AGENT_TMPDIR` points to the worktree's disposable `.agent-tmp/` directory.
The helper adds `/.agent-tmp/` to the repository's local Git excludes and
marks the directory with `.agent-guards-owned`. It rejects tracked files,
symlinked directories and nonempty unmarked directories. Store only
reproducible diagnostics there. Save source and important results elsewhere
in the worktree. The shared cache survives deletion of linked worktrees.
