#!/bin/sh
# Checks a git range or the staged diff for obvious secrets. Uses gitleaks when installed and a
# built-in reviewer otherwise, so CI and pre-commit always run something.
# Usage: sh scripts/check/secrets.sh [--staged | base..head]   (default: origin/{{integration_branch}}..HEAD)
set -eu
cd "$(git rev-parse --show-toplevel)"
target=${1:-origin/{{integration_branch}}..HEAD}
if command -v gitleaks >/dev/null 2>&1; then
    if [ "$target" = --staged ]; then
        exec gitleaks git --staged --pre-commit --no-banner --redact .
    fi
    exec gitleaks git --no-banner --redact --log-opts="$target" .
fi
if [ "$target" = --staged ]; then
    diff=$(git diff --cached -U0)
else
    diff=$(git diff "$target" -U0)
fi
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
printf '%s\n' "$diff" | awk '
    /^\+/ && !/^\+\+\+/ { print substr($0, 2) }
' > "$tmp"
if grep -En '(-----BEGIN (RSA |OPENSSH |EC |PGP )?PRIVATE KEY-----|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})' "$tmp"; then
    echo "possible secret in the change; remove it or use gitleaks: allowlist" >&2
    exit 1
fi
