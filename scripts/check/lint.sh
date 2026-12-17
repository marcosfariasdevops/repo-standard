#!/bin/sh
# Lints the repository's own shell, Python and generated agent files without requiring project tools.
set -eu
cd "$(git rev-parse --show-toplevel)"
bad=0

# shell syntax: every *.sh and every hook under scripts/hooks
files=$(find scripts -type f \( -name '*.sh' -o -path 'scripts/hooks/*' \) 2>/dev/null | sort || true)
for f in $files; do
    sh -n "$f" || { echo "lint: shell syntax: $f"; bad=1; }
done
if command -v shellcheck >/dev/null 2>&1; then
    # shellcheck disable=SC2086 # paths hold no spaces in the standard layout
    shellcheck -S warning $files || bad=1
fi

# Python syntax
for f in $(find . \( -name .git -o -name node_modules -o -name .venv -o -name dist -o -name build -o -name target -o -name .astro -o -name .wrangler -o -name .cloudflare -o -name .serena \) -prune -o -name '*.py' -print | sort); do
    python3 -m py_compile "$f" || { echo "lint: python syntax: $f"; bad=1; }
done
# remove __pycache__ left by py_compile in source trees
find . \( -name .git -o -name node_modules -o -name .venv -o -name dist -o -name build -o -name target -o -name .astro -o -name .wrangler -o -name .cloudflare -o -name .serena \) -prune -o -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

# generated agent files must match the role source
if [ -f scripts/agents/render.py ]; then
    python3 scripts/agents/render.py --check || bad=1
fi

[ "$bad" = 0 ] || { echo "lint: failed" >&2; exit 1; }
echo "lint: ok"
