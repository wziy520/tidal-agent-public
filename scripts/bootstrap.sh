#!/usr/bin/env bash
# TidalAgent local bootstrap: preflight -> env -> infra -> migrate -> seed ->
# services -> verify.  Idempotent by default; --reset is the only destructive
# flag.  When images cannot be pulled (offline/proxy), --memory prints the
# fake-first workflow instead of pretending the stack is up.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_DIR="$ROOT/deploy/compose"
COMPOSE_FILE="$COMPOSE_DIR/docker-compose.yml"
ENV_FILE="$COMPOSE_DIR/.env"
TIDAL_HOME="${TIDAL_HOME:-$HOME/.tidal}"
DRY_RUN=0
RESET=0
NO_CONSOLE=0
ONLY_INFRA=0
MEMORY=0
CHECK_ONLY=0
INFRA_TIMEOUT=180

usage() {
  cat <<'EOF'
Usage: scripts/bootstrap.sh [options]

  --dry-run        print the 10 steps and commands, change nothing
  --check-only     run preflight dependency checks and exit
  --memory         no docker stack; print fake-first memory-mode workflow
  --only-infra     start only pg/redis/minio/mailpit
  --no-console     do not start the console dev server
  --reset          docker compose down -v (DESTRUCTIVE: deletes volumes)
  --infra-timeout  seconds to wait for infra healthy (default 180)
  -h, --help       show this help
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --check-only) CHECK_ONLY=1 ;;
    --memory) MEMORY=1 ;;
    --only-infra) ONLY_INFRA=1 ;;
    --no-console) NO_CONSOLE=1 ;;
    --reset) RESET=1 ;;
    --infra-timeout) shift; INFRA_TIMEOUT="${1:?missing value}" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

log() { printf '%s\n' "$*"; }
step() { log "[$1/10] $2"; }
simulate() { log "[dry-run] $*"; }
run() {
  if [ "$DRY_RUN" -eq 1 ]; then simulate "$*"; else "$@"; fi
}

have() { command -v "$1" >/dev/null 2>&1; }

version_ge() {
  # version_ge MAJOR MINOR required_major required_minor
  local major="$1" minor="$2" req_major="$3" req_minor="$4"
  [ "$major" -gt "$req_major" ] || { [ "$major" -eq "$req_major" ] && [ "$minor" -ge "$req_minor" ]; }
}

check_python() {
  if ! have python3; then
    log "ERROR: python3 not found (required >= 3.12)"; return 1
  fi
  local raw major minor
  raw="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
  major="${raw%%.*}"; minor="${raw##*.}"
  if [ -z "$raw" ] || ! version_ge "$major" "$minor" 3 12; then
    log "ERROR: python >= 3.12 required (found ${raw:-unknown})"; return 1
  fi
  return 0
}

check_node() {
  if ! have node; then
    log "ERROR: node >= 20 not found (install Node or use --no-console)"; return 1
  fi
  local raw major
  raw="$(node --version 2>/dev/null | sed 's/^v//')"
  major="${raw%%.*}"
  if [ -z "$raw" ] || [ "$major" -lt 20 ]; then
    log "ERROR: node >= 20 required (found ${raw:-unknown})"; return 1
  fi
  return 0
}

check_docker() {
  if ! have docker; then
    log "ERROR: docker not found (use --memory for the fake-first workflow)"; return 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    log "ERROR: docker compose v2 plugin required"; return 1
  fi
  if ! docker info >/dev/null 2>&1; then
    log "ERROR: docker daemon not running (use --memory for the fake-first workflow)"; return 1
  fi
  return 0
}

check_deps() {
  if [ -x "$ROOT/platform/.venv/bin/python" ]; then return 0; fi
  if have uv; then return 0; fi
  if python3 -m pip --version >/dev/null 2>&1; then return 0; fi
  log "ERROR: no Python deps environment (platform/.venv, uv, or pip)"
  return 1
}

check_ports() {
  local busy=0
  for port in 5432 6379 9000 8000 8001 8002 8003 8004 8005 5173; do
    if have lsof && lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
      log "ERROR: port $port already in use"; busy=1
    fi
  done
  return "$busy"
}

preflight() {
  local failed=0
  check_python || failed=1
  check_deps || failed=1
  check_docker || failed=1
  if [ "$NO_CONSOLE" -eq 0 ]; then check_node || failed=1; fi
  check_ports || failed=1
  return "$failed"
}

if [ "$CHECK_ONLY" -eq 1 ]; then
  log "[check-only] dependency preflight"
  if preflight; then
    log "[check-only] OK"
    exit 0
  fi
  log "[check-only] FAILED: fix the errors above or use --memory"
  exit 1
fi

if [ "$DRY_RUN" -eq 1 ]; then
  step 1 "Preflight: python>=3.12, uv/pip deps, docker compose v2, node>=20, ports 5432/6379/9000/8000-8005/5173"
  simulate "check_python && check_deps && check_docker && check_node && check_ports"
else
  step 1 "Preflight"
  preflight || { log "preflight failed; re-run with --memory (fake-first) or fix dependencies"; exit 1; }
fi

step 2 "Environment: $ENV_FILE from .env.example + openssl rand -hex 32"
if [ "$DRY_RUN" -eq 1 ]; then
  simulate "cp $COMPOSE_DIR/.env.example $ENV_FILE"
  simulate "replace TIDAL_DEV_AUTH_SECRET with openssl rand -hex 32"
else
  mkdir -p "$TIDAL_HOME"
  if [ ! -f "$ENV_FILE" ]; then
    cp "$COMPOSE_DIR/.env.example" "$ENV_FILE"
    if have openssl; then
      secret="$(openssl rand -hex 32)"
      sed -i.bak "s/^TIDAL_DEV_AUTH_SECRET=.*/TIDAL_DEV_AUTH_SECRET=$secret/" "$ENV_FILE"
      rm -f "$ENV_FILE.bak"
    else
      log "WARN: openssl missing; set TIDAL_DEV_AUTH_SECRET manually"
    fi
  fi
  log "env ready: $ENV_FILE (idempotent)"
fi

if [ "$MEMORY" -eq 1 ]; then
  step 3 "Memory mode: skipping docker compose stack"
  log "[memory] fake-first workflow (no cluster, no docker):"
  log "  cd $ROOT/scripts && PYTHONPATH=.:../platform ../platform/.venv/bin/python -m loadgen.cli --mode fake --scenario 10k-steady --scale 0.01"
  log "  cd $ROOT && PYTHONPATH=platform platform/.venv/bin/python -m uvicorn services.apiserver.main:app --port 8000"
  log "  cd $ROOT/console && npm install && npm run dev"
  for n in 4 5 6 7 8 9 10; do step "$n" "skipped in memory mode"; done
  exit 0
fi

step 3 "Infra: docker compose up pg redis minio mailpit"
if [ "$RESET" -eq 1 ]; then
  log "[reset] docker compose down -v --remove-orphans (destructive)"
  run docker compose -f "$COMPOSE_FILE" down -v --remove-orphans
fi
if [ "$DRY_RUN" -eq 1 ]; then
  simulate "docker compose -f $COMPOSE_FILE up -d --wait --wait-timeout $INFRA_TIMEOUT pg redis minio mailpit"
else
  if ! docker compose -f "$COMPOSE_FILE" up -d --wait --wait-timeout "$INFRA_TIMEOUT" pg redis minio mailpit; then
    log "ERROR: infra images unavailable or unhealthy (registry proxy/timeout?)."
    log "       Re-run with --memory for the fake-first workflow, or pull images manually."
    exit 3
  fi
fi

step 4 "Object storage: create tidal-artifacts/checkpoints/logs buckets"
run docker compose -f "$COMPOSE_FILE" run --rm minio-init

step 5 "Database migration: alembic upgrade head (apiserver only)"
if [ -f "$ROOT/platform/alembic.ini" ]; then
  run docker compose -f "$COMPOSE_FILE" run --rm apiserver alembic upgrade head
else
  log "skip: platform/alembic.ini not present yet (runner/apiserver create schema in dev)"
  if [ "$DRY_RUN" -eq 1 ]; then simulate "alembic upgrade head (when migrations land)"; fi
fi

step 6 "Seed dev tenant/templates"
if [ -f "$ROOT/scripts/seed_dev.py" ]; then
  run python3 "$ROOT/scripts/seed_dev.py" --tenant dev --quota-profile dev
else
  log "skip: scripts/seed_dev.py not present; apiserver seeds templates on boot"
fi

step 7 "Tenant provisioning (requires KUBECONFIG)"
if have kubectl && [ -f "$ROOT/scripts/provision-tenants.sh" ]; then
  run "$ROOT/scripts/provision-tenants.sh" --tenant dev
else
  log "skip: kubectl or scripts/provision-tenants.sh unavailable"
fi

step 8 "Start services: apiserver scheduler runner watchdog model-gateway mcp-gateway"
if [ "$ONLY_INFRA" -eq 1 ]; then
  log "skip: --only-infra"
elif [ "$DRY_RUN" -eq 1 ]; then
  simulate "docker compose -f $COMPOSE_FILE up -d apiserver scheduler runner watchdog model-gateway mcp-gateway"
else
  docker compose -f "$COMPOSE_FILE" up -d apiserver scheduler runner watchdog model-gateway mcp-gateway
fi

step 9 "Console dev server (5173)"
if [ "$NO_CONSOLE" -eq 1 ] || [ "$ONLY_INFRA" -eq 1 ]; then
  log "skip: console disabled by flag"
elif [ "$DRY_RUN" -eq 1 ]; then
  simulate "docker compose -f $COMPOSE_FILE up -d console"
else
  docker compose -f "$COMPOSE_FILE" up -d console
fi

step 10 "Verify /healthz and console"
if [ "$DRY_RUN" -eq 1 ]; then
  simulate "poll http://localhost:8000-8005/healthz and http://localhost:5173"
  simulate "print service URLs, dev token, mailpit http://localhost:8025"
else
  healthy=0
  for port in 8000 8001 8002 8003 8004 8005; do
    for _ in $(seq 1 60); do
      if curl -fsS --noproxy '*' "http://127.0.0.1:$port/healthz" >/dev/null 2>&1; then
        log "  :$port healthy"; healthy=$((healthy + 1)); break
      fi
      sleep 1
    done
  done
  if [ "$healthy" -lt 6 ]; then
    log "ERROR: only $healthy/6 services healthy; docker compose logs --tail=200"
    exit 4
  fi
  log "ready: console http://localhost:5173  mailpit http://localhost:8025"
  log "dev auth secret: see $ENV_FILE (TIDAL_DEV_AUTH_SECRET)"
fi