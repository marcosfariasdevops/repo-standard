#!/bin/sh
# Stack gate entry point. A profile or repository provides scripts/check/stack.sh for its own checks.
set -eu
cd "$(git rev-parse --show-toplevel)"
if [ -f scripts/check/stack.sh ]; then
    sh scripts/check/stack.sh
else
    echo "gate: no stack checks configured (add scripts/check/stack.sh)"
fi
