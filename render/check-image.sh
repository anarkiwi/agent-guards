#!/bin/bash
# Usage: render/check-image.sh IMAGE
# Fails unless IMAGE carries exactly the tree render.py writes from this
# checkout, file for file and mode for mode.
set -euo pipefail
image=$1
root=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"; [ -z "${cid:-}" ] || docker rm "$cid" >/dev/null' EXIT
python3 "$root/render/render.py" "$work/expected"
cid=$(docker create "$image" /none)
mkdir "$work/image"
docker export "$cid" | tar -x -C "$work/image" usr
diff -r "$work/expected/usr" "$work/image/usr"
(cd "$work/expected" && find usr -type f -printf '%m %p\n' | sort) > "$work/expected.modes"
(cd "$work/image" && find usr -type f -printf '%m %p\n' | sort) > "$work/image.modes"
diff "$work/expected.modes" "$work/image.modes"
test -x "$work/image/usr/local/lib/agent-guards/git-hooks/pre-commit"
test -x "$work/image/usr/local/lib/agent-guards/pre_commit.py"
echo "check-image: $image matches: $(wc -l < "$work/image.modes") files"
