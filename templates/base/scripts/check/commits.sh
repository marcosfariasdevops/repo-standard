#!/bin/sh
# Fails when a non-merge commit in the range has a bad header or names no issue (#n).
# Usage: sh scripts/check/commits.sh [base..head]   (default: origin/dev..HEAD)
set -eu
cd "$(git rev-parse --show-toplevel)"
range=${1:-origin/dev..HEAD}
bad=0
for sha in $(git rev-list --no-merges "$range"); do
    header=$(git log -1 --format=%s "$sha")
    if ! printf '%s\n' "$header" | sh scripts/check/commit_header.sh 2>/dev/null; then
        echo "$(git log -1 --format='%h %s' "$sha")"
        bad=1
        continue
    fi
    case $header in 'Revert "'*) continue ;; esac
    if ! git log -1 --format=%B "$sha" | grep -Eq '(^|[^[:alnum:]])#[0-9]+([^[:alnum:]_]|$)'; then
        echo "$(git log -1 --format='%h %s' "$sha") has no issue reference"
        bad=1
    fi
done
[ "$bad" = 0 ] || {
    echo "commits must use Conventional Commits headers and carry Refs #n" >&2
    exit 1
}
