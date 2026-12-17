#!/bin/sh
# Queues auto-merge for a reviewed ready pull request and cleans up once merged.
# Usage: sh scripts/dev/finish.sh [<pr>] [--wait] | --sweep
set -eu
interval=${FINISH_INTERVAL:-30}
timeout=${FINISH_TIMEOUT:-3600}
pr=
wait=
sweep=
for arg; do
    case $arg in
        --wait) wait=1 ;;
        --sweep) sweep=1 ;;
        -*) echo "finish.sh: unknown option $arg" >&2; exit 2 ;;
        *) pr=$arg ;;
    esac
done
[ -n "$pr" ] || [ -n "$sweep" ] || pr=$(gh pr view --json number | jq -r .number)
caller=$(pwd -P)
main=$(cd "$(git rev-parse --path-format=absolute --git-common-dir)/.." && pwd)
cd "$main"
integration=$(python3 -B scripts/lib/config.py get integration_branch dev)
merge_method=$(python3 -B scripts/lib/config.py get merge_method merge)
auto_merge=$(python3 -B scripts/lib/config.py get auto_merge true)
case $merge_method in
    merge) merge_flag=--merge ;;
    squash) merge_flag=--squash ;;
    rebase) merge_flag=--rebase ;;
    *) echo "finish.sh: unsupported merge_method $merge_method" >&2; exit 1 ;;
esac
kept=
keep() { echo "finish.sh: kept $1" >&2; kept=1; }

clean_up() {
    branch=$1
    shift
    case $branch in "$integration" | main | master | milestone/*) return 0 ;; esac
    git show-ref --verify --quiet "refs/heads/$branch" || return 0
    in=
    for base; do
        if git merge-base --is-ancestor "$branch" "$base" 2>/dev/null; then in=1; break; fi
    done
    if [ -z "$in" ]; then
        keep "$branch: commits not in the base branches"
        return 0
    fi
    path=$(git worktree list --porcelain | awk -v ref="branch refs/heads/$branch" '/^worktree / { p = substr($0, 10) } $0 == ref { print p }')
    if [ "$path" = "$main" ]; then
        keep "$branch: the main checkout is on it"
        return 0
    fi
    if [ -n "$path" ]; then
        if [ -n "$(git -C "$path" status --porcelain)" ]; then
            keep "$branch and $path: worktree has uncommitted changes"
            return 0
        fi
        git worktree remove "$path"
        echo "finish.sh: removed $path"
        case $caller/ in "$path"/*) echo "finish.sh: cd $main" ;; esac
    fi
    git branch -q -D "$branch"
    echo "finish.sh: deleted $branch"
}
update_dev() {
    path=$(git worktree list --porcelain | awk '/^worktree / { p = substr($0, 10) } $0 == "branch refs/heads/'"$integration"'" { print p }')
    if [ -n "$path" ]; then
        git -C "$path" merge -q --ff-only "origin/$integration" || keep "$integration: cannot fast-forward in $path"
    elif git show-ref --verify --quiet "refs/heads/$integration"; then
        git fetch -q . "origin/$integration:$integration" || keep "$integration: cannot fast-forward"
    fi
}
if [ -n "$sweep" ]; then
    git fetch -q --prune origin
    for branch in $(git for-each-ref --format='%(refname:short) %(upstream:track)' refs/heads | sed -n 's/ \[gone\]$//p'); do
        # shellcheck disable=SC2046
        clean_up "$branch" "origin/$integration" $(git for-each-ref --format='%(refname:short)' 'refs/remotes/origin/milestone/*')
    done
    update_dev
    exit 0
fi

view() {
    gh pr view "$pr" --json number,state,isDraft,baseRefName,headRefName,headRefOid,mergeStateStatus,closingIssuesReferences,statusCheckRollup
}
conflict() {
    [ "$(printf '%s' "$json" | jq -r .mergeStateStatus)" = DIRTY ] || return 0
    echo "finish.sh: #$pr conflicts with $base; merge $base into the branch and push" >&2
    exit 1
}
checks_failed() {
    sha=$1
    runs=$(gh api "repos/{owner}/{repo}/commits/$sha/check-runs?filter=latest" 2>/dev/null || echo '{"check_runs":[]}')
    status=$(gh api "repos/{owner}/{repo}/commits/$sha/status" 2>/dev/null || echo '{"state":"pending","total_count":0,"statuses":[]}')
    failed=$(printf '%s' "$runs" | jq -r '[.check_runs // [] | sort_by(.id) | group_by(.name) | map(last) | .[] | select(.name != "review-gate" and .status == "completed" and (.conclusion == "failure" or .conclusion == "cancelled" or .conclusion == "timed_out"))] | length' 2>/dev/null || echo 0)
    st_failed=$(printf '%s' "$status" | jq -r 'if ((.statuses // []) | length) > 0 then [.statuses[] | select(.context != "review" and (.state == "failure" or .state == "error"))] | length elif ((.total_count // 0) > 0 and (.state == "failure" or .state == "error")) then 1 else 0 end' 2>/dev/null || echo 0)
    [ "${failed:-0}" != 0 ] || [ "${st_failed:-0}" != 0 ]
}
checks_pending() {
    sha=$1
    python3 -B - "$sha" <<'PY'
import json
import subprocess
import sys

sys.path.insert(0, "scripts/lib")
import config  # noqa: E402

sha = sys.argv[1]


def api(path):
    proc = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {}


runs_data = api(f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?filter=latest")
status = api(f"repos/{{owner}}/{{repo}}/commits/{sha}/status")
latest = {}
for run in runs_data.get("check_runs") or []:
    name = run.get("name")
    if name is None:
        continue
    prev = latest.get(name)
    if prev is None or (run.get("id") or 0) >= (prev.get("id") or 0):
        latest[name] = run
runs = list(latest.values())
if any(run.get("status") != "completed" for run in runs):
    sys.exit(0)
statuses = status.get("statuses") or []
total_count = status.get("total_count")
if total_count is None:
    total_count = len(statuses)
if statuses:
    if any(entry.get("context") != "review" and entry.get("state") == "pending" for entry in statuses):
        sys.exit(0)
elif total_count > 0 and status.get("state") == "pending":
    sys.exit(0)
required = config.load_config().get("required_checks", ["check", "review"])
for context in required:
    if context == "review":
        continue
    ok = any(
        run.get("name") == context and run.get("status") == "completed" and run.get("conclusion") == "success"
        for run in runs
    ) or any(
        entry.get("context") == context and entry.get("state") == "success"
        for entry in statuses
    )
    if not ok:
        sys.exit(0)
sys.exit(1)
PY
}
json=$(view)
state=$(printf '%s' "$json" | jq -r .state)
base=$(printf '%s' "$json" | jq -r .baseRefName)
head=$(printf '%s' "$json" | jq -r .headRefOid)
head_branch=$(printf '%s' "$json" | jq -r .headRefName)

if [ "$state" = OPEN ]; then
    m=$(printf '%s' "$head_branch" | sed -n 's|^milestone/\([0-9][0-9]*\)-.*|\1|p')
    if [ -n "$m" ] && [ "$base" = "$integration" ]; then
        open=$(gh api "repos/{owner}/{repo}/milestones/$m" --jq '.open_issues // empty') || open=
        case $open in
            '' | *[!0-9]*) echo "finish.sh: could not read milestone $m; not merging" >&2; exit 1 ;;
            0) ;;
            *) echo "finish.sh: milestone $m still has $open open issues" >&2; exit 1 ;;
        esac
    fi
    if [ "$(printf '%s' "$json" | jq -r .isDraft)" = true ]; then
        echo "finish.sh: #$pr is a draft; mark it ready once findings are applied (gh pr ready $pr)" >&2
        exit 1
    fi
    conflict
    python3 -B scripts/check/review_gate.py --pr "$pr" --head "$head" || exit 1
    if [ "$auto_merge" = true ]; then
        gh pr merge "$pr" --auto "$merge_flag" --match-head-commit "$head"
        echo "finish.sh: auto-merge queued for #$pr; GitHub merges once check and review pass"
        if [ -z "$wait" ]; then
            echo "finish.sh: run sh scripts/dev/finish.sh $pr again once merged to clean up"
            exit 0
        fi
        waited=0
        while [ "$state" = OPEN ]; do
            if checks_failed "$head"; then
                echo "finish.sh: a check of #$pr failed; see sh scripts/dev/ci.sh $pr" >&2
                exit 1
            fi
            conflict
            [ "$waited" -lt "$timeout" ] || { echo "finish.sh: #$pr did not merge within $timeout s" >&2; exit 1; }
            sleep "$interval"
            waited=$((waited + interval))
            json=$(view)
            state=$(printf '%s' "$json" | jq -r .state)
        done
    else
        if checks_failed "$head"; then
            echo "finish.sh: a check of #$pr failed; see sh scripts/dev/ci.sh $pr" >&2
            exit 1
        fi
        waited=0
        while checks_pending "$head"; do
            if [ -z "$wait" ]; then
                echo "finish.sh: checks still pending for #$pr; rerun with --wait or after sh scripts/dev/ci.sh $pr" >&2
                exit 1
            fi
            conflict
            [ "$waited" -lt "$timeout" ] || { echo "finish.sh: #$pr did not merge within $timeout s" >&2; exit 1; }
            sleep "$interval"
            waited=$((waited + interval))
            json=$(view)
            state=$(printf '%s' "$json" | jq -r .state)
            [ "$state" = OPEN ] || break
            if checks_failed "$head"; then
                echo "finish.sh: a check of #$pr failed; see sh scripts/dev/ci.sh $pr" >&2
                exit 1
            fi
        done
        if [ "$state" = OPEN ]; then
            gh pr merge "$pr" "$merge_flag" --match-head-commit "$head"
            echo "finish.sh: merged #$pr"
            json=$(view)
            state=$(printf '%s' "$json" | jq -r .state)
            if [ "$state" = OPEN ]; then
                tries=0
                while [ "$state" = OPEN ] && [ "$tries" -lt 5 ]; do
                    sleep 1
                    tries=$((tries + 1))
                    json=$(view)
                    state=$(printf '%s' "$json" | jq -r .state)
                done
            fi
        fi
    fi
fi
if [ "$state" != MERGED ]; then
    echo "finish.sh: #$pr is $state, not merged" >&2
    exit 1
fi
git fetch -q --prune origin
# shellcheck disable=SC2046
clean_up "$head_branch" "origin/$base"
update_dev
issues=$(printf '%s' "$json" | jq -r '.closingIssuesReferences[]?.number' 2>/dev/null || true)
own=$(printf '%s' "$head_branch" | sed -n 's|^[a-z]*/\([0-9][0-9]*\)-.*|\1|p')
if [ "$base" != "$integration" ] && [ -n "$own" ]; then
    issues="$issues
$own"
fi
for issue in $(printf '%s\n' "$issues" | sort -u); do
    [ -n "$issue" ] || continue
    if [ "$(gh issue view "$issue" --json state --jq .state)" = OPEN ]; then
        gh issue close "$issue" --comment "Done in #$pr." >/dev/null
        echo "finish.sh: closed #$issue"
    fi
done
[ -z "$kept" ] || exit 1
