#!/bin/sh
# Opens a release pull request from integration_branch into release_branch.
# Usage: sh scripts/dev/release.sh [--body-file <file>] [--dry-run]
set -eu
body=
dry=
usage="usage: sh scripts/dev/release.sh [--body-file <file>] [--dry-run]"
while [ $# -gt 0 ]; do
    case $1 in
        --body-file) [ $# -ge 2 ] || { echo "$usage" >&2; exit 2; }; body=$2; shift 2 ;;
        --dry-run) dry=1; shift ;;
        *) echo "release.sh: unknown option $1" >&2; exit 2 ;;
    esac
done
top=$(git rev-parse --show-toplevel)
integration=$(python3 "$top/scripts/lib/config.py" get integration_branch dev)
release=$(python3 "$top/scripts/lib/config.py" get release_branch master)
git fetch -q origin "$integration" "$release"
count=$(git rev-list --count "origin/$release..origin/$integration")
if [ "$count" = 0 ]; then
    echo "release.sh: $integration has no new commits beyond $release" >&2
    exit 0
fi
existing=$(gh pr list --head "$integration" --base "$release" --state open --json url --jq '.[0].url // empty')
if [ -n "$existing" ]; then
    echo "release.sh: $integration into $release is open already" >&2
    echo "$existing"
    exit 0
fi
title="chore(release): merge $integration into $release"
if [ -n "$dry" ]; then
    echo "release.sh: would open \"$title\" from $integration into $release ($count commits)" >&2
    exit 0
fi
tmp=
trap '[ -z "$tmp" ] || rm -f "$tmp"' EXIT
if [ -n "$body" ]; then
    [ -f "$body" ] || { echo "release.sh: missing --body-file $body" >&2; exit 1; }
    text=$body
else
    tmp=$(mktemp)
    require_attr=$(python3 "$top/scripts/lib/config.py" get require_attribution false)
    {
        printf '## Release\n\n'
        git log --oneline "origin/$release..origin/$integration" | sed 's/^/- /'
        if [ "$require_attr" = true ]; then
            printf '\nGenerated with release.sh\n'
        fi
    } > "$tmp"
    text=$tmp
fi
gh pr create --base "$release" --head "$integration" --title "$title" --body-file "$text"
