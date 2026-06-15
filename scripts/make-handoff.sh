#!/usr/bin/env bash
# Produce a clean zip for handing the tool to a customer.
# Uses `git archive` so ONLY tracked files ship — never .env, .venv/, build/,
# or __pycache__ (all git-ignored). Run from the package root.
set -euo pipefail
cd "$(dirname "$0")/.."

if ! git rev-parse --git-dir >/dev/null 2>&1; then
  echo "Not a git repo. Run: git init && git add -A && git commit -m init" >&2
  exit 1
fi

OUT="${1:-atlan-cortex-deploy.zip}"
git archive --format=zip -o "$OUT" HEAD
echo "Clean handoff archive → $OUT"
echo "Contents (must contain .env.template but NOT .env / build/ / .venv):"
unzip -l "$OUT" | grep -E "\.env|build/|\.venv" || echo "  (no secrets/build/venv — good)"
