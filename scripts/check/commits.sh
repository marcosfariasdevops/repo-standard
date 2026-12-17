#!/bin/sh
# Fails when a non-merge commit in the range has a bad header, no issue reference (#n)
# or no Co-Authored-By model/vendor trailer.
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
    body=$(git log -1 --format=%B "$sha")
    if ! printf '%s\n' "$body" | grep -Eq '^Co-Authored-By: [^<>]+ <[^ <>@]+@[^ <>@]+\.[^ <>@]+>$'; then
        echo "$(git log -1 --format='%h %s' "$sha") has no Co-Authored-By model/vendor trailer"
        bad=1
    fi
    case $header in 'Revert "'*) continue ;; esac
    if ! printf '%s\n' "$body" | grep -Eq '(^|[^[:alnum:]])#[0-9]+([^[:alnum:]_]|$)'; then
        echo "$(git log -1 --format='%h %s' "$sha") has no issue reference"
        bad=1
    fi
done
[ "$bad" = 0 ] || {
    echo "commits must use Conventional Commits headers, carry Refs #n and end with Co-Authored-By: <model> <noreply@vendor>" >&2
    exit 1
}
