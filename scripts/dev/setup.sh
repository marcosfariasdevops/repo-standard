#!/bin/sh
# Enables the local hooks and checks the tools the workflow uses. Safe to run repeatedly.
set -eu
cd "$(git rev-parse --show-toplevel)"
for tool in gh jq python3 git; do
    command -v "$tool" >/dev/null 2>&1 || { echo "setup.sh: install $tool, then rerun" >&2; exit 1; }
done
gh auth status >/dev/null 2>&1 || { echo "setup.sh: run gh auth login, then rerun" >&2; exit 1; }
git config core.hooksPath scripts/hooks
echo "setup.sh: hooks enabled (scripts/hooks)"
