#!/usr/bin/env bash
# TidalAgent memory-mode dev stack: all six services in one uvicorn process.
#
#   ./scripts/run_dev.sh
#
# Memory adapters + a fake Kubernetes gateway are used, so no PostgreSQL,
# Redis, S3 or cluster is required.  The scheduler/watchdog loops run inside
# the same process and a driver completes submitted tasks after a few seconds.
#
# Mounted services (single port, one prefix per service):
#   http://localhost:${TIDAL_DEVSTACK_PORT:-8080}/apiserver/api/v1
#   /apiserver/healthz   /scheduler/healthz   /runner/healthz
#   /watchdog/healthz    /modelgateway/healthz /mcpgateway/healthz
#   /modelgateway/v1/chat/completions   /mcpgateway/mcp/{server}
#
# Environment:
#   TIDAL_DEVSTACK_PORT      listen port (default 8080)
#   TIDAL_DEV_AUTH_SECRET    HMAC secret for /apiserver/api/v1/auth/dev-token
#                            (default below is dev-only; never use in prod)
#   TIDAL_WATCHDOG_INTERVAL_S / TIDAL_SCHEDULE_INTERVAL_S  loop cadence
#   TIDAL_LOG_LEVEL          uvicorn log level (default info)
#
# The model gateway always runs with its deterministic mock upstream in this
# mode; point it at real endpoints only through the production config.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLATFORM="${ROOT}/platform"
cd "${PLATFORM}"

if [[ ! -x .venv/bin/python ]]; then
  echo "error: ${PLATFORM}/.venv is missing; create it with: python3 -m venv .venv && .venv/bin/pip install -e ." >&2
  exit 1
fi

export TIDAL_DEV_AUTH_SECRET="${TIDAL_DEV_AUTH_SECRET:-dev-only-secret-change-me-0123456789abcdef}"

PORT="${TIDAL_DEVSTACK_PORT:-8080}"
LOG_LEVEL="${TIDAL_LOG_LEVEL:-info}"

echo "tidal dev stack (memory mode) on http://0.0.0.0:${PORT}"
echo "  dev login: POST /apiserver/api/v1/auth/dev-token {\"uid\":\"dev\",\"role\":\"platform-admin\"}"
exec .venv/bin/python -m uvicorn services.wiring.devstack:app \
  --host 0.0.0.0 --port "${PORT}" --log-level "${LOG_LEVEL}"