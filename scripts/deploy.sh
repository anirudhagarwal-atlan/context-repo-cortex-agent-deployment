#!/usr/bin/env bash
# One-shot wrapper: download repos from Atlan, build the package, deploy to Snowflake.
#
#   ./scripts/deploy.sh            # download → package → deploy → verify (prompts before deploy)
#   ./scripts/deploy.sh --yes      # no confirmation prompt
#   ./scripts/deploy.sh package    # offline only: download + package, no Snowflake
#
set -euo pipefail
cd "$(dirname "$0")/.."

# Prefer uv if available, else a local venv.
if command -v uv >/dev/null 2>&1; then
  RUN="uv run atlan-cortex-deploy"
  uv sync --quiet
else
  if [[ ! -d .venv ]]; then python3 -m venv .venv; fi
  # shellcheck disable=SC1091
  source .venv/bin/activate
  pip install -q -e .
  RUN="atlan-cortex-deploy"
fi

case "${1:-all}" in
  package)
    $RUN download
    $RUN package
    echo "Offline package ready in build/deploy/. Review, then run: ./scripts/deploy.sh"
    ;;
  --yes|-y)
    $RUN all --yes
    ;;
  *)
    $RUN all
    ;;
esac
