# Fleet host keys

On each run, a client's `run.sh` refreshes `~/.ssh/fleet/known_hosts` and
`~/.ssh/fleet/ssh_config` with `/usr/local/lib/agent-guards/fleet/known_hosts.py` (adding any keys the inventory
publishes for those hosts in `ssh_known_hosts` beside it), run in the image it has
just built (which carries `python3-yaml`):

- GitHub's keys, from the `ssh_keys` that `https://api.github.com/meta` publishes.
- Every ssh host in the `FLEET_GROUP` (default `all`) of the ansible inventory
  at `FLEET_INVENTORY`. Each host's `ansible_connection`, `ansible_host`,
  `ansible_host_fallbacks` and `ansible_port` are merged as ansible merges them
  -- `group_vars` by group depth then name, inline inventory vars, `host_vars`
  -- reading files and directories alike, skipping vault-encrypted files,
  `!vault` values and templated ones. Hosts whose connection is not ssh-based
  (`local`, for instance) are left out. Each remaining host is scanned with
  `ssh-keyscan` at its `ansible_host` and fallbacks (or `<host>.<DNS_SEARCH>`
  without one) on its port, and recorded under the inventory name, every
  address, each resolved IP, and `<host>.<DNS_SEARCH>` where that resolves to
  the same machine. A non-22 port is written `[name]:port`, as ssh looks it up.

`ssh_config` holds a `Host` block per inventory name whose `ansible_host` or
port differs from what ssh would use by default, so `ssh numbers` and
`ssh numbers.vandervecken.com` reach port 2222 exactly as ansible does.

Every address is scanned by its own concurrent `ssh-keyscan`, so a refresh takes
as long as the slowest host -- in practice the 5 s timeout of one that never
answers. A host that does not answer keeps its entries from the previous file,
and each file is replaced by rename, so a failed run leaves the last good one in
place. All three variables can be set per host in `hosts/<hostname>.sh`.

The directory, not the files, is mounted read-only at `/etc/ssh/fleet`, so a
rename on the host is visible in a running session at once. That lets `run.sh`
start the session without waiting: only the first run, with no `known_hosts` to
fall back on, scans in the foreground; later runs refresh in the background,
logging to `~/.ssh/fleet/scan.log`. The image's
`/etc/ssh/ssh_config.d/10-known-hosts.conf` reads both and sets

    Include /etc/ssh/fleet/ssh_config
    GlobalKnownHostsFile /etc/ssh/fleet/known_hosts
    UserKnownHostsFile /dev/null
    StrictHostKeyChecking yes
    UpdateHostKeys no

ssh only ever reads a global known_hosts, so no session can add, rotate or
replace a trusted key, and a host outside the list fails at once with
`Host key verification failed` instead of prompting. To reach a new machine,
add it to the inventory; the next run's refresh picks it up.

Test with `cd fleet && pytest -n auto --dist=worksteal`.

# Remote builder

A client's `run.sh` hands its session the host account's remote buildx builder
with `/usr/local/lib/agent-guards/fleet/builder.py`, read from the image it has
just built and run by the host's `python3` in isolated mode, so that nothing in the project directory
it is started from is imported:

    BUILDER_ARGS=()
    mapfile -d '' BUILDER_ARGS < <(
        docker run --rm --network none --entrypoint cat "${IMAGE}" \
            /usr/local/lib/agent-guards/fleet/builder.py 2>/dev/null |
            python3 -I - args ${AGENT_BUILDER+"${AGENT_BUILDER}"})

The builder is `finf-build` unless `AGENT_BUILDER` names another; an empty value
passes none. Nothing is printed where the account has no such builder. Otherwise
the `docker run` options are:

- the definition (`~/.docker/buildx/instances/<name>`) in the environment;
- the directory of each TLS file it names, read-only at the same path;
- the group of each client key, as a supplementary group;
- each endpoint's name at the address the host resolves it to (loopback
  addresses excepted), so an `/etc/hosts` override applies in the session.

The entrypoint writes the definition into the container's own buildx state,
with `builder.py seed`. The session uses the builder by name
(`docker buildx build --builder finf-build`, or `BUILDX_BUILDER`); its default
builder is unchanged, and [`build_guard.py`](guards.md#build_guardpy) denies an
image build that does not select the builder. The image needs the docker buildx
plugin.
