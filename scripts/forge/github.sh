#!/bin/sh
# Applies or audits the GitHub configuration of this repository from .standard.toml.
# Usage: sh scripts/forge/github.sh setup | audit
set -eu
cmd=${1:-}
case $cmd in setup | audit) ;; *) echo "usage: sh scripts/forge/github.sh setup|audit" >&2; exit 2 ;; esac
cd "$(git rev-parse --show-toplevel)"
command -v gh >/dev/null 2>&1 || { echo "github.sh: gh is required" >&2; exit 1; }
cfg() {
    python3 -B scripts/lib/config.py get "$@"
}
integration=$(cfg integration_branch dev)
release=$(cfg release_branch master)
required=$(cfg required_checks "check review" | tr '\n' ' ')
merge_method=$(cfg merge_method merge)
auto_merge=$(cfg auto_merge true)
delete_head_branch=$(cfg delete_head_branch true)
enforce_admins=$(cfg enforce_admins true)
rulesets=$(cfg rulesets true)
allow_merge=false
allow_squash=false
allow_rebase=false
case $merge_method in
    merge) allow_merge=true ;;
    squash) allow_squash=true ;;
    rebase) allow_rebase=true ;;
    *) echo "github.sh: unsupported merge_method $merge_method" >&2; exit 1 ;;
esac
checks_json=$(python3 -B - <<'PY'
import json
import sys

sys.path.insert(0, "scripts/lib")
import config  # noqa: E402

checks = config.load_config().get("required_checks", ["check", "review"])
print(json.dumps([{"context": str(c)} for c in checks]))
PY
)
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

ruleset_fail() {
    err=$1
    case $err in
        *403* | *"Upgrade to GitHub Pro"*)
            echo "github.sh: rulesets require GitHub Pro or a public repository; set rulesets = false in .standard.toml for private GitHub Free repositories" >&2
            ;;
    esac
    [ -z "$err" ] || printf '%s\n' "$err" >&2
    exit 1
}

ruleset_payload() {
    rs_name=$1 includes=$2 block_deletion=$3
    deletion_rule=
    if [ "$block_deletion" = true ]; then
        deletion_rule='    {"type": "deletion"},
'
    fi
    cat <<EOF
{
  "name": "$rs_name",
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
        "required_status_checks": $checks_json
      }
    },
${deletion_rule}    {"type": "non_fast_forward"}
  ],
  "bypass_actors": []
}
EOF
}

apply_ruleset() {
    rs_name=$1 includes=$2 block_deletion=$3
    payload=$(mktemp)
    ruleset_payload "$rs_name" "$includes" "$block_deletion" > "$payload"
    out=$(gh api "repos/$repo/rulesets" --jq ".[] | select(.name == \"$rs_name\") | .id" 2>&1) || { rm -f "$payload"; ruleset_fail "$out"; }
    id=$(printf '%s\n' "$out" | head -n 1)
    if [ -n "$id" ]; then
        out=$(gh api --method PUT "repos/$repo/rulesets/$id" --input "$payload" 2>&1) || { rm -f "$payload"; ruleset_fail "$out"; }
        echo "github.sh: updated ruleset $rs_name"
    else
        out=$(gh api --method POST "repos/$repo/rulesets" --input "$payload" 2>&1) || { rm -f "$payload"; ruleset_fail "$out"; }
        echo "github.sh: created ruleset $rs_name"
    fi
    rm -f "$payload"
}

audit_ruleset() {
    rs_name=$1 block_deletion=$2
    shift 2
    out=$(gh api "repos/$repo/rulesets" --jq ".[] | select(.name == \"$rs_name\") | .id" 2>&1) || ruleset_fail "$out"
    rules=$(printf '%s\n' "$out" | head -n 1)
    if [ -z "$rules" ]; then
        bad "ruleset $rs_name is missing"
        return 0
    fi
    rs=$(gh api "repos/$repo/rulesets/$rules")
    [ "$(printf '%s' "$rs" | jq -r .enforcement)" = active ] || bad "ruleset $rs_name enforcement is not active"
    if [ "$enforce_admins" = true ]; then
        [ "$(printf '%s' "$rs" | jq -r '.bypass_actors | length')" = 0 ] || bad "ruleset $rs_name has bypass actors"
    fi
    for ref in "$@"; do
        printf '%s' "$rs" | jq -e --arg r "$ref" '.conditions.ref_name.include | index($r)' >/dev/null || bad "ruleset $rs_name does not include $ref"
    done
    for ctx in $required; do
        printf '%s' "$rs" | jq -e --arg c "$ctx" '.rules[] | select(.type == "required_status_checks") | .parameters.required_status_checks[] | select(.context == $c)' >/dev/null || bad "required check $ctx missing from ruleset $rs_name"
    done
    printf '%s' "$rs" | jq -e '.rules[] | select(.type == "pull_request") | .parameters.required_review_thread_resolution == true' >/dev/null || bad "ruleset $rs_name does not resolve conversations"
    if [ "$block_deletion" = true ]; then
        printf '%s' "$rs" | jq -e '.rules[] | select(.type == "deletion")' >/dev/null || bad "ruleset $rs_name does not block deletions"
        if printf '%s' "$rs" | jq -e '.conditions.ref_name.include | index("refs/heads/milestone/*")' >/dev/null; then
            bad "ruleset $rs_name must not include refs/heads/milestone/*"
        fi
    elif printf '%s' "$rs" | jq -e '.rules[] | select(.type == "deletion")' >/dev/null; then
        bad "ruleset $rs_name must allow deletions"
    fi
    printf '%s' "$rs" | jq -e '.rules[] | select(.type == "non_fast_forward")' >/dev/null || bad "ruleset $rs_name does not block force-push"
}

if [ "$cmd" = setup ]; then
    gh api --method PATCH "repos/$repo" \
        -F "allow_auto_merge=$auto_merge" \
        -F "delete_branch_on_merge=$delete_head_branch" \
        -F "allow_merge_commit=$allow_merge" \
        -F "allow_squash_merge=$allow_squash" \
        -F "allow_rebase_merge=$allow_rebase" >/dev/null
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
    if [ "$rulesets" = false ]; then
        echo "github.sh: skipping rulesets (rulesets = false in .standard.toml)"
    else
        apply_ruleset repo-standard "$(printf '"refs/heads/%s", "refs/heads/%s"' "$integration" "$release")" true
        apply_ruleset repo-standard-milestones '"refs/heads/milestone/*"' false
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
check_bool allow_auto_merge "$auto_merge"
check_bool delete_branch_on_merge "$delete_head_branch"
check_bool allow_merge_commit "$allow_merge"
check_bool allow_squash_merge "$allow_squash"
check_bool allow_rebase_merge "$allow_rebase"
got_default=$(printf '%s' "$settings" | jq -r .default_branch)
[ "$got_default" = "$release" ] || bad "default_branch is $got_default, want $release"
for l in $labels; do
    gh label list --limit 100 --json name --jq '.[].name' | grep -qx "$l" || bad "missing label $l"
done
if [ "$rulesets" = false ]; then
    echo "github.sh: skipping rulesets audit (rulesets = false in .standard.toml)"
else
    audit_ruleset repo-standard true "refs/heads/$integration" "refs/heads/$release"
    audit_ruleset repo-standard-milestones false "refs/heads/milestone/*"
fi
[ "$problems" = 0 ] || exit 1
echo "github.sh: audit ok for $repo"
