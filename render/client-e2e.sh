#!/bin/bash
# Usage: render/client-e2e.sh CLIENT_IMAGE GUARDS_IMAGE
# Installs GUARDS_IMAGE's tree into CLIENT_IMAGE with the lines docs/clients.md
# gives, then checks in a throwaway repo inside the container that commit
# enforcement stops an unformatted `git commit -n` and a hooks path override.
set -euo pipefail
client=$1
guards=$2
tag=agent-guards-e2e:local
user=$(docker image inspect -f '{{.Config.User}}' "$client")
docker build -q -t "$tag" - <<EOF >/dev/null
FROM $guards AS guards
FROM $client
USER root
COPY --from=guards /usr/local/lib/agent-guards/ /usr/local/lib/agent-guards/
RUN git config --system core.hooksPath /usr/local/lib/agent-guards/git-hooks \
    && ln -sf /usr/local/lib/agent-guards/git-wrapper /usr/local/bin/git \
    && python3 -m compileall -q /usr/local/lib/agent-guards
USER ${user:-root}
EOF
docker run --rm --entrypoint bash "$tag" -c '
set -u
total=10 done=0 failed=0
check() {
    local what=$1
    shift
    done=$((done + 1))
    if "$@" >/tmp/e2e.out 2>&1; then
        echo "[$done/$total] ok: $what"
    else
        echo "[$done/$total] FAILED: $what"
        sed "s/^/    /" /tmp/e2e.out
        failed=1
    fi
}
refused() { ! "$@"; }
repo=$(mktemp -d)/repo
git init -q -b main "$repo" && cd "$repo"
git config user.name e2e && git config user.email e2e@example.invalid
check "git on PATH is the wrapper" test "$(readlink -f "$(command -v git)")" = /usr/local/lib/agent-guards/git-wrapper
printf "def f(a):\n    return a\n" > ok.py && git add ok.py
check "a formatted commit passes" git commit -qm ok
check "Codex cannot credit Claude" refused env CODEX_THREAD_ID=e2e git commit --allow-empty -qm attribution -m "Co-authored-by: Claude Opus 5 <noreply@anthropic.com>"
printf "def f( a ):\n  return  a\n" > bad.py && git add bad.py
check "the wrapper refuses git commit -n" refused git commit -qnm bad
check "the pre-commit hook refuses the commit" refused git commit -qm bad
check "the reference-transaction hook refuses /usr/bin/git commit -n" refused /usr/bin/git commit -qnm bad
check "no commit was recorded" test "$(git rev-list --count HEAD)" = 1
check "the wrapper refuses git config core.hooksPath /dev/null" refused git config core.hooks""Path /dev/null
check "the repo config is unchanged" refused /usr/bin/git config --local --get core.hooksPath
check "a read-only query passes" git config --show-origin --get core.hooksPath
exit $failed
'
