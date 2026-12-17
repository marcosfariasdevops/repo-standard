#!/bin/sh
# Stack gate for repo-standard itself.
set -eu
cd "$(git rev-parse --show-toplevel)"
python3 standard.py check .
python3 -m unittest discover -s tests -t tests
