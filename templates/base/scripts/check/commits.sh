#!/bin/sh
# Fails when a non-merge commit in the range has a bad header, no issue reference (#n)
# or an invalid/missing Co-Authored-By trailer when required.
# Commits by Dependabot need only the header: it cannot name an issue or add the trailer.
# A commit author can be forged, so this skips only those two rules, never the header or the review.
# Usage: sh scripts/check/commits.sh [base..head]   (default: origin/{{integration_branch}}..HEAD)
set -eu
cd "$(git rev-parse --show-toplevel)"
range=${1:-origin/{{integration_branch}}..HEAD}
require_attr=$(python3 scripts/lib/config.py get require_attribution false)
bad=0
for sha in $(git rev-list --no-merges "$range"); do
    header=$(git log -1 --format=%s "$sha")
    if ! printf '%s\n' "$header" | sh scripts/check/commit_header.sh 2>/dev/null; then
        echo "$(git log -1 --format='%h %s' "$sha")"
        bad=1
        continue
    fi
    case $(git log -1 --format=%ae "$sha") in *'+dependabot[bot]@users.noreply.github.com') continue ;; esac
    body=$(git log -1 --format=%B "$sha")
    if printf '%s\n' "$body" | grep -Eiq '^Co-Authored-By:' || [ "$require_attr" = true ]; then
        if ! printf '%s\n' "$body" | grep -Eiq '^Co-Authored-By: [^<>]+ <[^ <>@]+@[^ <>@]+\.[^ <>@]+>$'; then
            echo "$(git log -1 --format='%h %s' "$sha") has missing or invalid Co-Authored-By trailer"
            bad=1
        fi
    fi
    case $header in 'Revert "'*) continue ;; esac
    if ! printf '%s\n' "$body" | grep -Eq '(^|[^[:alnum:]])#[0-9]+([^[:alnum:]_]|$)'; then
        echo "$(git log -1 --format='%h %s' "$sha") has no issue reference"
        bad=1
    fi
done
[ "$bad" = 0 ] || {
    echo "commits must use Conventional Commits headers and carry Refs #n (and valid Co-Authored-By when attributed or required)" >&2
    exit 1
}
