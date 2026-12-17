#!/bin/sh
# Waits for a pull request's CI and prints failed checks and a bounded log summary.
# Uses the latest check run per name and the combined commit status, so superseded runs do not count.
# Usage: sh scripts/dev/ci.sh [--full-log] [<pr>]
set -eu
interval=${CI_INTERVAL:-30}
full_log=
if [ "${1:-}" = --full-log ]; then full_log=1; shift; fi
pr=${1:-}
[ -n "$pr" ] || pr=$(gh pr view --json number | jq -r .number)
read_head() { gh pr view "$pr" --json headRefOid --jq .headRefOid; }
said=
while :; do
    head=$(read_head)
    runs=$(gh api "repos/{owner}/{repo}/commits/$head/check-runs?filter=latest" --jq '{check_runs: (.check_runs | sort_by(.id) | group_by(.name) | map(last))}' 2>/dev/null || echo '{"check_runs":[]}')
    status=$(gh api "repos/{owner}/{repo}/commits/$head/status" 2>/dev/null || echo '{"state":"pending","statuses":[]}')
    total=$(printf '%s' "$runs" | jq '.check_runs | length')
    stat_total=$(printf '%s' "$status" | jq '.statuses | length')
    pending_runs=$(printf '%s' "$runs" | jq '[.check_runs[] | select(.status != "completed")] | length')
    pending_status=$(printf '%s' "$status" | jq '[.statuses[] | select(.state == "pending")] | length')
    pending_state=$(printf '%s' "$status" | jq -r .state)
    if [ "$((total + stat_total))" -gt 0 ] && [ "$pending_runs" = 0 ] && [ "$pending_status" = 0 ] && [ "$pending_state" != pending ]; then
        break
    fi
    [ -n "$said" ] || { echo "ci.sh: waiting for the checks of #$pr"; said=1; }
    sleep "$interval"
done

failed=$(printf '%s' "$runs" | jq -r '.check_runs[] | select(.status == "completed" and (.conclusion == "failure" or .conclusion == "cancelled" or .conclusion == "timed_out")) | "FAIL \(.name) \(.html_url // "")"')
stat_failed=$(printf '%s' "$status" | jq -r '.statuses[] | select(.state == "failure" or .state == "error") | "FAIL \(.context) (status)"')
all_failed=$(printf '%s\n%s\n' "$failed" "$stat_failed" | sed '/^$/d')
if [ -z "$all_failed" ]; then
    echo "ci.sh: #$pr passed"
    exit 0
fi
printf '%s\n' "$all_failed" | while IFS= read -r line; do
    echo "$line"
    url=$(printf '%s' "$line" | awk '{print $3}')
    job=$(printf '%s' "$url" | sed -n 's|.*/job/\([0-9][0-9]*\).*|\1|p')
    [ -n "$job" ] || continue
    if [ -n "$full_log" ]; then
        gh run view --job "$job" --log-failed 2>&1 | sed 's/^/    /'
    else
        gh run view --job "$job" --log-failed 2>&1 | tail -n 15 | sed 's/^/    /'
    fi
done
exit 1
