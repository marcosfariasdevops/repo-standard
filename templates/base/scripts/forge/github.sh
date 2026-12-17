#!/bin/sh
# Applies or audits the GitHub configuration of this repository from .standard.toml.
# Usage: sh scripts/forge/github.sh setup | audit
set -eu
cmd=${1:-}
case $cmd in setup | audit) ;; *) echo "usage: sh scripts/forge/github.sh setup|audit" >&2; exit 2 ;; esac
cd "$(git rev-parse --show-toplevel)"
command -v gh >/dev/null 2>&1 || { echo "github.sh: gh is required" >&2; exit 1; }
cfg() {
    python3 - "$1" <<'PY'
import sys, tomllib
data = tomllib.load(open(".standard.toml", "rb"))
key = sys.argv[1]
value = data[key]
if isinstance(value, bool):
    print("true" if value else "false")
elif isinstance(value, list):
    print("\n".join(str(x) for x in value))
else:
    print(value)
PY
}
integration=$(cfg integration_branch)
release=$(cfg release_branch)
required=$(cfg required_checks | tr '\n' ' ')
labels="review:light review:standard review:deep bug enhancement documentation"

repo=$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)
[ -n "$repo" ] || { echo "github.sh: not a GitHub repository or gh is not authenticated" >&2; exit 1; }

ensure_label() {
    name=$1 color=$2 desc=$3
    if ! gh label list --limit 100 --json name --jq '.[].name' | grep -qx "$name"; then
        gh label create "$name" --color "$color" --description "$desc" >/dev/null
        echo "github.sh: created label $name"
    fi
}

ruleset_payload() {
    includes=$1
    cat <<EOF
{
  "name": "repo-standard",
  "target": "branch",
  "enforcement": "active",
  "conditions": {
    "ref_name": {
      "include": [$includes],
      "exclude": []
    }
  },
  "rules": [
    {
      "type": "pull_request",
      "parameters": {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews_on_push": false,
        "require_code_owner_review": false,
        "require_last_push_approval": false,
        "required_review_thread_resolution": true
      }
    },
    {
      "type": "required_status_checks",
      "parameters": {
        "strict_required_status_checks_policy": false,
        "do_not_enforce_on_create": false,
        "required_status_checks": [
          {"context": "check"},
          {"context": "review"}
        ]
      }
    },
    {"type": "deletion"},
    {"type": "non_fast_forward"}
  ],
  "bypass_actors": []
}
EOF
}

if [ "$cmd" = setup ]; then
    gh api --method PATCH "repos/$repo" \
        -F allow_auto_merge=true \
        -F delete_branch_on_merge=true \
        -F allow_merge_commit=true \
        -F allow_squash_merge=false \
        -F allow_rebase_merge=false >/dev/null
    found=$(gh api "repos/$repo/branches/$release" --jq .name 2>/dev/null || true)
    if [ "$found" != "$release" ]; then
        base_sha=$(gh api "repos/$repo/git/ref/heads/$integration" --jq .object.sha)
        gh api --method POST "repos/$repo/git/refs" -f ref="refs/heads/$release" -f sha="$base_sha" >/dev/null
        echo "github.sh: created branch $release from $integration"
    fi
    gh api --method PATCH "repos/$repo" -f default_branch="$release" >/dev/null
    ensure_label review:light ede7f6 "Light review tier"
    ensure_label review:standard fbca04 "Standard review tier"
    ensure_label review:deep b60205 "Deep review tier"
    ensure_label bug d73a4a "Something is not working"
    ensure_label enhancement a2eeef "New feature or request"
    ensure_label documentation 0075ca "Docs improvement"
    includes=$(printf '"refs/heads/%s", "refs/heads/%s", "refs/heads/milestone/*"' "$integration" "$release")
    payload=$(mktemp)
    trap 'rm -f "$payload"' EXIT
    ruleset_payload "$includes" > "$payload"
    id=$(gh api "repos/$repo/rulesets" --jq '.[] | select(.name == "repo-standard") | .id' | head -n 1)
    if [ -n "$id" ]; then
        gh api --method PUT "repos/$repo/rulesets/$id" --input "$payload" >/dev/null
        echo "github.sh: updated ruleset repo-standard"
    else
        gh api --method POST "repos/$repo/rulesets" --input "$payload" >/dev/null
        echo "github.sh: created ruleset repo-standard"
    fi
    echo "github.sh: GitHub settings applied for $repo"
    exit 0
fi

# audit
problems=0
bad() { echo "audit: $1"; problems=1; }
settings=$(gh api "repos/$repo")
check_bool() {
    field=$1 want=$2
    got=$(printf '%s' "$settings" | jq -r ".$field")
    [ "$got" = "$want" ] || bad "$field is $got, want $want"
}
check_bool allow_auto_merge true
check_bool delete_branch_on_merge true
check_bool allow_merge_commit true
check_bool allow_squash_merge false
check_bool allow_rebase_merge false
got_default=$(printf '%s' "$settings" | jq -r .default_branch)
[ "$got_default" = "$release" ] || bad "default_branch is $got_default, want $release"
for l in $labels; do
    gh label list --limit 100 --json name --jq '.[].name' | grep -qx "$l" || bad "missing label $l"
done
rules=$(gh api "repos/$repo/rulesets" --jq '.[] | select(.name == "repo-standard") | .id' | head -n 1)
if [ -z "$rules" ]; then
    bad "ruleset repo-standard is missing"
else
    rs=$(gh api "repos/$repo/rulesets/$rules")
    [ "$(printf '%s' "$rs" | jq -r .enforcement)" = active ] || bad "ruleset enforcement is not active"
    [ "$(printf '%s' "$rs" | jq -r '.bypass_actors | length')" = 0 ] || bad "ruleset has bypass actors"
    for ref in "refs/heads/$integration" "refs/heads/$release" "refs/heads/milestone/*"; do
        printf '%s' "$rs" | jq -e --arg r "$ref" '.conditions.ref_name.include | index($r)' >/dev/null || bad "ruleset does not include $ref"
    done
    for ctx in $required; do
        printf '%s' "$rs" | jq -e --arg c "$ctx" '.rules[] | select(.type == "required_status_checks") | .parameters.required_status_checks[] | select(.context == $c)' >/dev/null || bad "required check $ctx missing from ruleset"
    done
    printf '%s' "$rs" | jq -e '.rules[] | select(.type == "pull_request") | .parameters.required_review_thread_resolution == true' >/dev/null || bad "ruleset does not resolve conversations"
    printf '%s' "$rs" | jq -e '.rules[] | select(.type == "deletion")' >/dev/null || bad "ruleset does not block deletions"
    printf '%s' "$rs" | jq -e '.rules[] | select(.type == "non_fast_forward")' >/dev/null || bad "ruleset does not block force-push"
fi
[ "$problems" = 0 ] || exit 1
echo "github.sh: audit ok for $repo"
