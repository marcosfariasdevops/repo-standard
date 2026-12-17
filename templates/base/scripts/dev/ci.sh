#!/bin/sh
# Waits for a pull request's CI and prints failed checks and a bounded log summary.
# Usage: sh scripts/dev/ci.sh [--full-log] [<pr>]
set -eu
interval=${CI_INTERVAL:-30}
full_log=
if [ "${1:-}" = --full-log ]; then full_log=1; shift; fi
pr=${1:-}
[ -n "$pr" ] || pr=$(gh pr view --json number | jq -r .number)
said=
while :; do
    checks=$(gh pr checks "$pr" --json name,bucket,link 2>/dev/null || true)
    if printf '%s' "$checks" | jq -e 'length > 0 and all(.[]; .bucket != "pending")' >/dev/null 2>&1; then
        break
    fi
    [ -n "$said" ] || { echo "ci.sh: waiting for the checks of #$pr"; said=1; }
    sleep "$interval"
done
failed=$(printf '%s' "$checks" | jq -r '.[] | select(.bucket == "fail" or .bucket == "cancel") | "\(.name) \(.link)"')
if [ -z "$failed" ]; then
    echo "ci.sh: #$pr passed"
    exit 0
fi
printf '%s\n' "$failed" | while read -r name link; do
    echo "FAIL $name $link"
    job=$(printf '%s' "$link" | sed -n 's|.*/job/\([0-9][0-9]*\).*|\1|p')
    [ -n "$job" ] || continue
    if [ -n "$full_log" ]; then
        gh run view --job "$job" --log-failed 2>&1 | sed 's/^/    /'
    else
        gh run view --job "$job" --log-failed 2>&1 | tail -n 15 | sed 's/^/    /'
    fi
done
exit 1
