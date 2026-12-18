#!/bin/sh
# Computes review tier or validates and posts a pull request review verdict.
# Usage: sh scripts/dev/review.sh --tier <pr>
#        sh scripts/dev/review.sh <pr> --body-file <file>
set -eu
mode=post
pr=
body=
usage="usage: sh scripts/dev/review.sh --tier <pr> | <pr> --body-file <file>"
while [ $# -gt 0 ]; do
    case $1 in
        --tier) mode=tier; shift ;;
        --body-file) [ $# -ge 2 ] || { echo "$usage" >&2; exit 2; }; body=$2; shift 2 ;;
        -*) echo "review.sh: unknown option $1" >&2; exit 2 ;;
        *) pr=$1; shift ;;
    esac
done
[ -n "$pr" ] || { echo "$usage" >&2; exit 2; }
top=$(git rev-parse --show-toplevel)
if [ "$mode" = tier ]; then
    exec python3 -B "$top/scripts/check/review_tier.py" --pr "$pr"
fi
[ -f "$body" ] || { echo "review.sh: --body-file <file> is required" >&2; exit 2; }
head_oid=$(gh pr view "$pr" --json headRefOid --jq .headRefOid)
local_head=$(git rev-parse HEAD)
if [ "$local_head" != "$head_oid" ]; then
    echo "review.sh: local HEAD ($local_head) does not match PR #$pr head ($head_oid)" >&2
    exit 1
fi
python3 -B - "$top" "$body" "$head_oid" <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "scripts" / "check"))
import review_tier  # noqa: E402

body = Path(sys.argv[2]).read_text()
head = sys.argv[3].lower()
parsed = review_tier.parse_verdict(body)
if parsed is None:
    print(
        "review.sh: first non-empty line must match: "
        "Verdict: approve|request changes, reviewed by <model>, round <r>, "
        "risk low|high, tier light|standard|deep, commit <sha>",
        file=sys.stderr,
    )
    raise SystemExit(1)
_verdict, _tier, commit = parsed
if not head.startswith(commit.lower()):
    print(f"review.sh: verdict commit {commit} does not match PR head {head}", file=sys.stderr)
    raise SystemExit(1)
PY
gh pr review "$pr" --comment --body-file "$body"
