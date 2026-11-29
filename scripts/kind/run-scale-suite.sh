#!/usr/bin/env bash
# Run the real multi-node scale evidence suite on the 3-node kind cluster.
#
#   scripts/kind/run-scale-suite.sh
#
# Phase A: raw multi-node Jobs (no Kueue) for scheduling/completion latency.
# Phase B: Kueue-suspended Jobs + quota/borrowing/preemption/HoldAndDrain.
# Both phases snapshot apiserver /etc d metrics before and after so the
# control-plane write rate and etcd fsync latency can be reported.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd)
CLUSTER_NAME=${CLUSTER_NAME:-tidal-scale}
CONTEXT="kind-$CLUSTER_NAME"
PYTHON=${PYTHON:-"$REPO_ROOT/platform/.venv/bin/python"}
KUBECTL=${KUBECTL:-kubectl}
LOADGEN_IMAGE=${LOADGEN_IMAGE:-tidal-loadgen:1}
EVIDENCE_DIR=${EVIDENCE_DIR:-/tmp/tidal-scale-evidence}
REPORT_DIR=${REPORT_DIR:-"$EVIDENCE_DIR/reports"}
RAW_JOBS=${RAW_JOBS:-1000}
RAW_WAVE=${RAW_WAVE:-100}
KUEUE_JOBS=${KUEUE_JOBS:-600}

export NO_PROXY=127.0.0.1,localhost,::1
export no_proxy="$NO_PROXY"
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy 2>/dev/null || true
export PYTHONPATH="$REPO_ROOT/scripts:$REPO_ROOT/platform"

mkdir -p "$EVIDENCE_DIR" "$REPORT_DIR"
LOG="$EVIDENCE_DIR/scale-suite.log"
: >"$LOG"

log() {
  printf '%s\n' "$*" | tee -a "$LOG"
}

snapshot() {
  "$KUBECTL" --context "$CONTEXT" get --raw /metrics >"$1"
  # etcd listens on 127.0.0.1:2381 inside the control-plane node; scrape it
  # there (proxy env vars are unset, otherwise curl would try 127.0.0.1:1087).
  docker exec -e http_proxy= -e https_proxy= -e HTTP_PROXY= -e HTTPS_PROXY= \
    "${CLUSTER_NAME}-control-plane" \
    curl -s --noproxy '*' http://127.0.0.1:2381/metrics >>"$1" || true
}

run_phase() {
  local name=$1
  shift
  log ""
  log "=== phase: $name ==="
  local start
  start=$(date +%s)
  set +e
  "$@" 2>&1 | tee -a "$LOG"
  local rc=${PIPESTATUS[0]}
  set -e
  local elapsed=$(( $(date +%s) - start ))
  log "[phase] $name rc=$rc elapsed=${elapsed}s"
  return "$rc"
}

log "# TidalAgent multi-node scale suite"
log "cluster: $CLUSTER_NAME  date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
log "kind: $(/tmp/tidal-tools/kind version 2>/dev/null || echo unknown)"
"$KUBECTL" --context "$CONTEXT" version >"$EVIDENCE_DIR/kubectl-version.txt" 2>&1 || true
"$KUBECTL" --context "$CONTEXT" get nodes -o wide | tee -a "$LOG"
"$KUBECTL" --context "$CONTEXT" get nodes -o yaml >"$EVIDENCE_DIR/topology-nodes.yaml"
"$KUBECTL" --context "$CONTEXT" -n kueue-system get pods -o wide | tee -a "$LOG"

RAW_RC=0
KUEUE_RC=0

snapshot "$EVIDENCE_DIR/metrics-before-raw.txt"
run_phase "raw-multi-node" \
  "$PYTHON" -m loadgen.cli --mode real --transport k8s \
  --kube-context "$CONTEXT" --namespace tidal-loadtest --image "$LOADGEN_IMAGE" \
  --jobs "$RAW_JOBS" --batch-size "$RAW_WAVE" --job-duration-s 0.2 \
  --request-cpu 5m --request-memory 8Mi --concurrency 100 \
  --scale-backoff-limit 5 --job-timeout-s 900 --report-dir "$REPORT_DIR" || RAW_RC=$?
snapshot "$EVIDENCE_DIR/metrics-after-raw.txt"
# The loadgen report wall time is authoritative; the snapshot diff uses the
# shell elapsed recorded in the log when available.
RAW_METRICS_ELAPSED=$(grep -oE '\[phase\] raw-multi-node rc=[0-9]+ elapsed=[0-9]+s' "$LOG" | tail -1 | grep -oE '[0-9]+s' | tr -d s || true)
RAW_METRICS_ELAPSED=${RAW_METRICS_ELAPSED:-120}
"$PYTHON" "$SCRIPT_DIR/metrics_snapshot.py" diff \
  "$EVIDENCE_DIR/metrics-before-raw.txt" "$EVIDENCE_DIR/metrics-after-raw.txt" \
  --elapsed "$RAW_METRICS_ELAPSED" \
  --output "$EVIDENCE_DIR/control-plane-raw.json" | tee -a "$LOG"

snapshot "$EVIDENCE_DIR/metrics-before-kueue.txt"
run_phase "kueue-multi-node" \
  "$PYTHON" -m loadgen.cli --mode real --transport k8s \
  --kube-context "$CONTEXT" --namespace tidal-kueue --image "$LOADGEN_IMAGE" \
  --jobs "$KUEUE_JOBS" --batch-size "$KUEUE_JOBS" --job-duration-s 0.2 \
  --request-cpu 50m --request-memory 32Mi --concurrency 200 \
  --scale-backoff-limit 5 --job-timeout-s 420 \
  --kueue-queue tidal-lq --kueue-suite \
  --kueue-quota-jobs 60 --kueue-job-cpu 100m --kueue-job-duration-s 3 \
  --kueue-timeout-s 420 \
  --kueue-borrow-jobs 30 \
  --kueue-preempt-low 40 --kueue-preempt-high 10 --kueue-preempt-duration-s 30 \
  --kueue-hold-drain-jobs 20 --kueue-hold-drain-duration-s 30 \
  --kueue-quota-cpu 4 --report-dir "$REPORT_DIR" || KUEUE_RC=$?
snapshot "$EVIDENCE_DIR/metrics-after-kueue.txt"
KUEUE_METRICS_ELAPSED=$(grep -oE '\[phase\] kueue-multi-node rc=[0-9]+ elapsed=[0-9]+s' "$LOG" | tail -1 | grep -oE '[0-9]+s' | tr -d s || true)
KUEUE_METRICS_ELAPSED=${KUEUE_METRICS_ELAPSED:-180}
"$PYTHON" "$SCRIPT_DIR/metrics_snapshot.py" diff \
  "$EVIDENCE_DIR/metrics-before-kueue.txt" "$EVIDENCE_DIR/metrics-after-kueue.txt" \
  --elapsed "$KUEUE_METRICS_ELAPSED" \
  --output "$EVIDENCE_DIR/control-plane-kueue.json" | tee -a "$LOG"

# Capture the final queue state for the report.
"$KUBECTL" --context "$CONTEXT" get clusterqueues -o yaml >"$EVIDENCE_DIR/clusterqueues-final.yaml"
"$KUBECTL" --context "$CONTEXT" get localqueues -A -o yaml >"$EVIDENCE_DIR/localqueues-final.yaml"

log ""
log "[suite] raw_rc=$RAW_RC kueue_rc=$KUEUE_RC"
log "[suite] reports: $REPORT_DIR"
log "[suite] metrics: $EVIDENCE_DIR/control-plane-*.json"

if [[ "$RAW_RC" -ne 0 || "$KUEUE_RC" -ne 0 ]]; then
  exit 1
fi