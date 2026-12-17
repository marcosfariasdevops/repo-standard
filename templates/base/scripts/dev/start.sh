#!/bin/sh
# Starts or continues work on an issue in its own worktree.
# Usage: sh scripts/dev/start.sh <n> [--type <type>]
#        sh scripts/dev/start.sh --new "<type>(<scope>): <title>" --body-file <file>
set -eu
n=
type=
new=
body=
while [ $# -gt 0 ]; do
    case $1 in
        --type) type=$2; shift 2 ;;
        --new) new=$2; shift 2 ;;
        --body-file) body=$2; shift 2 ;;
        -*) echo "start.sh: unknown option $1" >&2; exit 2 ;;
        *) n=$1; shift ;;
    esac
done
scripts=$(cd "$(dirname "$0")" && pwd)
main=$(cd "$(git rev-parse --path-format=absolute --git-common-dir)/.." && pwd)
root=$(dirname "$main")/$(basename "$main").worktrees

if [ -n "$new" ]; then
    [ -f "$body" ] || { echo "start.sh: --new needs --body-file <file>" >&2; exit 2; }
    n=$(gh issue create --title "$new" --body-file "$body" | sed -n 's|.*/issues/\([0-9][0-9]*\)$|\1|p')
    [ -n "$n" ] || { echo "start.sh: gh issue create printed no issue url" >&2; exit 1; }
    echo "start.sh: filed #$n" >&2
fi
case $n in '' | *[!0-9]*) echo "usage: sh scripts/dev/start.sh <n> | --new <title> --body-file <file>" >&2; exit 2 ;; esac

cd "$main"
git fetch -q --prune origin
gh pr list --state open --json number,headRefName,url | jq -r --arg n "$n" '.[] | select(.headRefName | test("^[a-z]+/" + $n + "-")) | "start.sh: open pull request \(.url) (\(.headRefName))"' >&2

worktree_of() {
    git worktree list --porcelain | awk -v ref="branch refs/heads/$1" '/^worktree / { p = substr($0, 10) } $0 == ref { print p }'
}

branch=$(git for-each-ref --format='%(refname:short)' "refs/heads/*/$n-*" | head -n 1)
if [ -n "$branch" ]; then
    path=$(worktree_of "$branch")
    if [ -n "$path" ]; then
        echo "start.sh: #$n continues in $path ($branch)" >&2
        echo "$path"
        exit 0
    fi
    path=$root/$(printf '%s' "$branch" | tr / -)
    git worktree add -q "$path" "$branch"
    echo "start.sh: #$n continues on $branch" >&2
else
    remote=$(git for-each-ref --format='%(refname:short)' "refs/remotes/origin/*/$n-*" | head -n 1)
    if [ -n "$remote" ]; then
        branch=${remote#origin/}
        path=$root/$(printf '%s' "$branch" | tr / -)
        git worktree add -q --track -b "$branch" "$path" "$remote"
        echo "start.sh: #$n continues on $remote" >&2
    else
        issue=$(gh issue view "$n" --json title,state,milestone)
        [ "$(printf '%s' "$issue" | jq -r .state)" = OPEN ] || { echo "start.sh: #$n is not open" >&2; exit 1; }
        title=$(printf '%s' "$issue" | jq -r .title)
        if [ -z "$type" ]; then
            type=$(printf '%s' "$title" | sed -n 's/^\([a-z][a-z]*\)\(([^()]*)\)\{0,1\}!\{0,1\}: .*/\1/p')
            case $type in
                build | chore | ci | docs | feat | fix | perf | refactor | revert | style | test) ;;
                *) echo "start.sh: title of #$n is not Conventional Commits ($title); pass --type <type>" >&2; exit 1 ;;
            esac
        fi
        words=$(printf '%s' "$title" | sed 's/^[a-z][a-z]*\(([^()]*)\)\{0,1\}!\{0,1\}: //')
        slug=$(python3 "$main/scripts/lib/config.py" slug "$words")
        [ -n "$slug" ] || { echo "start.sh: title of #$n leaves no word for the branch" >&2; exit 1; }
        branch=$type/$n-$slug
        path=$root/$(printf '%s' "$branch" | tr / -)
        integration=$(python3 "$main/scripts/lib/config.py" get integration_branch dev)
        base=origin/$integration
        milestone=$(printf '%s' "$issue" | jq -r '.milestone.number // empty')
        if [ -n "$milestone" ]; then
            integration_branch=$(git for-each-ref --format='%(refname:short)' "refs/remotes/origin/milestone/$milestone-*" | head -n 1)
            if [ -z "$integration_branch" ]; then
                integration_branch=origin/$(sh "$scripts/milestone.sh" start "$milestone")
                git fetch -q origin
            fi
            base=$integration_branch
        fi
        git worktree add -q --no-track -b "$branch" "$path" "$base"
        echo "start.sh: #$n starts on $branch from $base" >&2
    fi
fi
echo "$path"
