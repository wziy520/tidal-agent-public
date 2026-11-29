#!/usr/bin/env bash
# E5-T4: thin entrypoint for the quarterly DR drill (defaults to dry-run).
# Usage: scripts/dr_drill.sh --dry-run --observed-rto-seconds 1200 ...
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="$ROOT/scripts${PYTHONPATH:+:$PYTHONPATH}"
exec "${PYTHON:-python3}" -m dr.drill "$@"