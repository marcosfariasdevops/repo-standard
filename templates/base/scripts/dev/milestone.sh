#!/bin/sh
# Manages a milestone's integration branch on GitHub.
# Usage: sh scripts/dev/milestone.sh start|sync|finish <m> [--body-file <file>] [--dry-run]
set -eu
cmd=
m=
body=
dry=
usage="usage: sh scripts/dev/milestone.sh start|sync|finish <m> [--body-file <file>] [--dry-run]"
while [ $# -gt 0 ]; do
    case $1 in
        --body-file) [ $# -ge 2 ] || { echo "$usage" >&2; exit 2; }; body=$2; shift 2 ;;
        --dry-run) dry=1; shift ;;
        -*) echo "milestone.sh: unknown option $1" >&2; exit 2 ;;
        *) if [ -z "$cmd" ]; then cmd=$1; else m=$1; fi; shift ;;
    esac
done
case $cmd in start | sync | finish) ;; *) echo "$usage" >&2; exit 2 ;; esac
case $m in '' | *[!0-9]*) echo "$usage" >&2; exit 2 ;; esac
integration=$(python3 -c 'import tomllib; print(tomllib.load(open(".standard.toml","rb"))["integration_branch"])')
branch=$(git ls-remote --heads origin "refs/heads/milestone/$m-*" | sed -n '1s|.*refs/heads/||p')
if [ "$cmd" = start ]; then
    if [ -n "$branch" ]; then
        echo "milestone.sh: milestone $m already has $branch" >&2
        echo "$branch"
        exit 0
    fi
    milestone=$(gh api "repos/{owner}/{repo}/milestones/$m")
    [ "$(printf '%s' "$milestone" | jq -r .state)" = open ] || { echo "milestone.sh: milestone $m is not open" >&2; exit 1; }
    slug=$(printf '%s' "$milestone" | jq -r .title | tr 'A-Z' 'a-z' | tr -cs 'a-z0-9' '\n' |
        grep -vxE 'a|an|the|to|of|and|or|for|in|on|by|with|it|its|is|from|into|at|as' | head -n 4 | paste -sd - -)
    [ -n "$slug" ] || { echo "milestone.sh: title leaves no word for the branch" >&2; exit 1; }
    branch=milestone/$m-$slug
    git fetch -q origin "$integration"
    if [ -n "$dry" ]; then
        echo "milestone.sh: would push origin/$integration to $branch" >&2
    else
        git push -q origin "refs/remotes/origin/$integration:refs/heads/$branch"
        echo "milestone.sh: made $branch from origin/$integration" >&2
    fi
    echo "$branch"
    exit 0
fi
[ -n "$branch" ] || { echo "milestone.sh: milestone $m has no integration branch; run sh scripts/dev/milestone.sh start $m" >&2; exit 1; }
if [ "$cmd" = sync ]; then
    head=$integration base=$branch title="chore(milestone): sync $integration into $branch" draft=
else
    head=$branch base=$integration title="chore(milestone): merge $branch into $integration" draft=--draft
fi
existing=$(gh pr list --head "$head" --base "$base" --state open --json url --jq '.[0].url // empty')
if [ -n "$existing" ]; then
    echo "milestone.sh: $head into $base is open already" >&2
    echo "$existing"
    exit 0
fi
[ -f "$body" ] || { echo "milestone.sh: $cmd needs --body-file <file>" >&2; exit 1; }
if [ -n "$dry" ]; then
    echo "milestone.sh: would open \"$title\" from $head into $base${draft:+ as a draft}" >&2
    exit 0
fi
# shellcheck disable=SC2086
gh pr create --base "$base" --head "$head" $draft --title "$title" --body-file "$body"
