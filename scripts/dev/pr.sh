#!/bin/sh
# Pushes the current branch and opens its draft pull request if none is open, then prints its review tier.
# Usage: sh scripts/dev/pr.sh [--title <title>] --body-file <file>
set -eu
top=$(git rev-parse --show-toplevel)
title=
body=
while [ $# -gt 0 ]; do
    case $1 in
        --title) title=$2; shift 2 ;;
        --body-file) body=$2; shift 2 ;;
        *) echo "pr.sh: unknown argument $1" >&2; exit 2 ;;
    esac
done
branch=$(git symbolic-ref --short -q HEAD) || { echo "pr.sh: HEAD is detached; switch to the work branch" >&2; exit 1; }
n=$(printf '%s' "$branch" | sed -n 's|^[a-z]*/\([0-9][0-9]*\)-.*|\1|p')
[ -n "$n" ] || { echo "pr.sh: $branch is not a <type>/<n>-<slug> branch" >&2; exit 1; }
open=$(gh pr list --head "$branch" --state open --json number,url,baseRefName)
existing=$(printf '%s' "$open" | jq -r '.[0].url // empty')
[ -n "$existing" ] || [ -f "$body" ] || { echo "pr.sh: a new pull request needs --body-file <file>" >&2; exit 1; }
integration=$(python3 "$top/scripts/lib/config.py" get integration_branch dev)
if [ -z "$existing" ]; then
    issue=$(gh issue view "$n" --json title,milestone)
    [ -n "$title" ] || title=$(printf '%s' "$issue" | jq -r .title)
    base=$integration
    milestone=$(printf '%s' "$issue" | jq -r '.milestone.number // empty')
    if [ -n "$milestone" ]; then
        integration_branch=$(git ls-remote --heads origin "refs/heads/milestone/$milestone-*" | sed -n '1s|.*refs/heads/||p')
        [ -n "$integration_branch" ] || { echo "pr.sh: milestone $milestone has no integration branch; run sh scripts/dev/milestone.sh start $milestone" >&2; exit 1; }
        base=$integration_branch
    fi
fi
git push -q -u origin "$branch"
if [ -n "$existing" ]; then
    echo "$existing"
    pr_num=$(printf '%s' "$open" | jq -r '.[0].number')
    python3 "$top/scripts/check/review_tier.py" --pr "$pr_num" >&2
    exit 0
fi
text=$(mktemp)
trap 'rm -f "$text"' EXIT
if grep -Eqi "(close[sd]?|fix(e[sd])?|resolve[sd]?) #$n([^0-9]|$)" "$body"; then
    cat "$body" > "$text"
else
    { printf 'Closes #%s\n\n' "$n"; cat "$body"; } > "$text"
fi
url=$(gh pr create --base "$base" --draft --title "$title" --body-file "$text")
echo "$url"
pr_num=${url##*/}
python3 "$top/scripts/check/review_tier.py" --pr "$pr_num" >&2
