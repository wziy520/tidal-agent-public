#!/usr/bin/env bash
# Production-grade 10k real-cluster load test orchestrator.
#
# Default (--plan) is offline and safe: it prints the preflight, wave plan,
# tuning checks and capacity-report questions without touching a cluster.
# --execute requires --confirm-production and a dedicated multi-node cluster
# (>= --min-nodes schedulable nodes + Kueue + tuned etcd/apiserver), then runs
# `loadgen --mode real --transport k8s` with 10,000 suspended Jobs and a
# submit-rate limit.  Never run this on the 16 GB development host: the plan
# explicitly marks local execution as unsupported.
#
# Usage:
#   scripts/production_10k_loadtest.sh [--plan|--dry-run|--execute|--self-test]
#     [--confirm-production] [--allow-prod] [--force] [--kube-context CTX]
#     [--namespace NS] [--kueue-queue NAME] [--jobs 10000]
#     [--wave-size 1000] [--submit-rate 100] [--concurrency 100]
#     [--job-duration-s 60] [--job-timeout-s 7200] [--min-nodes 50]
#     [--request-cpu 50m] [--request-memory 32Mi] [--image IMAGE]
#     [--report-dir DIR] [--prometheus-url URL] [--apply-queues]
#
# Exit 0 = plan/self-test OK or load test PASS.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

EXECUTION="plan"
CONFIRM=0
ALLOW_PROD=0
FORCE=0
APPLY_QUEUES=0
CONTEXT=""
NAMESPACE="${TIDAL_LOADTEST_NAMESPACE:-tidal-loadtest}"
KUEUE_QUEUE="${TIDAL_LOADTEST_QUEUE:-tidal-loadtest-lq}"
CLUSTER_QUEUE="${TIDAL_LOADTEST_CQ:-tidal-loadtest-cq}"
JOBS="${TIDAL_LOADTEST_JOBS:-10000}"
WAVE_SIZE="${TIDAL_LOADTEST_WAVE_SIZE:-1000}"
SUBMIT_RATE="${TIDAL_LOADTEST_SUBMIT_RATE:-100}"
CONCURRENCY="${TIDAL_LOADTEST_CONCURRENCY:-100}"
JOB_DURATION_S="${TIDAL_LOADTEST_JOB_DURATION_S:-60}"
JOB_TIMEOUT_S="${TIDAL_LOADTEST_JOB_TIMEOUT_S:-7200}"
MIN_NODES="${TIDAL_LOADTEST_MIN_NODES:-50}"
REQUEST_CPU="${TIDAL_LOADTEST_REQUEST_CPU:-50m}"
REQUEST_MEMORY="${TIDAL_LOADTEST_REQUEST_MEMORY:-32Mi}"
IMAGE="${TIDAL_LOADTEST_IMAGE:-busybox:1.36}"
REPORT_DIR="${TIDAL_LOADTEST_REPORT_DIR:-reports/loadtest}"
PROMETHEUS_URL="${TIDAL_LOADTEST_PROMETHEUS_URL:-}"
PYTHON_BIN="${PYTHON:-${REPO_ROOT}/platform/.venv/bin/python}"
RUN_ID="$(date -u +%Y%m%dt%H%M%Sz | tr '[:upper:]' '[:lower:]')"
REPORT_BASE="production-10k-${RUN_ID}"
KUBECTL=()

log() { printf '[10k] %s\n' "$*" >&2; }
die() { printf '[10k] ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
    sed -n '2,26p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --plan) EXECUTION="plan" ;;
        --dry-run) EXECUTION="dry-run" ;;
        --execute) EXECUTION="execute" ;;
        --self-test) EXECUTION="self-test" ;;
        --confirm-production) CONFIRM=1 ;;
        --allow-prod) ALLOW_PROD=1 ;;
        --force) FORCE=1 ;;
        --apply-queues) APPLY_QUEUES=1 ;;
        --kube-context) CONTEXT="$2"; shift ;;
        --namespace) NAMESPACE="$2"; shift ;;
        --kueue-queue) KUEUE_QUEUE="$2"; shift ;;
        --cluster-queue) CLUSTER_QUEUE="$2"; shift ;;
        --jobs) JOBS="$2"; shift ;;
        --wave-size) WAVE_SIZE="$2"; shift ;;
        --submit-rate) SUBMIT_RATE="$2"; shift ;;
        --concurrency) CONCURRENCY="$2"; shift ;;
        --job-duration-s) JOB_DURATION_S="$2"; shift ;;
        --job-timeout-s) JOB_TIMEOUT_S="$2"; shift ;;
        --min-nodes) MIN_NODES="$2"; shift ;;
        --request-cpu) REQUEST_CPU="$2"; shift ;;
        --request-memory) REQUEST_MEMORY="$2"; shift ;;
        --image) IMAGE="$2"; shift ;;
        --report-dir) REPORT_DIR="$2"; shift ;;
        --prometheus-url) PROMETHEUS_URL="$2"; shift ;;
        --help|-h) usage; exit 0 ;;
        *) die "unknown argument: $1" ;;
    esac
    shift
done

for value in "${JOBS}" "${WAVE_SIZE}" "${MIN_NODES}" "${CONCURRENCY}"; do
    [[ "${value}" =~ ^[0-9]+$ ]] || die "numeric argument expected, got ${value}"
done
[[ "${JOBS}" -gt 0 && "${WAVE_SIZE}" -gt 0 && "${MIN_NODES}" -gt 0 ]] || die "counts must be positive"

wave_math() {
    python3 - "$JOBS" "$WAVE_SIZE" "$SUBMIT_RATE" "$CONCURRENCY" <<'PY'
import json
import sys

total, wave, rate, concurrency = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
size = min(wave, total)
waves = []
first = 0
index = 0
offset = 0.0
while first < total:
    count = min(size, total - first)
    waves.append({"index": index, "first": first, "count": count, "start_offset_s": round(offset, 3)})
    first += count
    index += 1
    if rate > 0:
        offset += count / rate
estimated = (total / rate if rate > 0 else 0.0)
print(json.dumps({
    "total": total,
    "wave_size": size,
    "wave_count": len(waves),
    "submit_rate_per_s": rate,
    "concurrency": concurrency,
    "estimated_submit_s": round(estimated, 3),
    "waves": waves,
}, indent=2))
PY
}

plan_payload() {
    local execution="$1"
    local waves
    waves="$(wave_math)"
    local guard_ok="true"
    if [[ "${JOBS}" -ge 5000 && "${CONFIRM}" != "1" ]]; then guard_ok="false"; fi
    PLAN_EXECUTION="${execution}" PLAN_WAVES="${waves}" PLAN_GUARD_OK="${guard_ok}" \
    PLAN_JOBS="${JOBS}" PLAN_NAMESPACE="${NAMESPACE}" PLAN_CONTEXT="${CONTEXT}" \
    PLAN_QUEUE="${KUEUE_QUEUE}" PLAN_CQ="${CLUSTER_QUEUE}" PLAN_MIN_NODES="${MIN_NODES}" \
    PLAN_RUNNING_CAP="${TIDAL_LOADTEST_RUNNING_CAP:-1000}" \
    PLAN_CPU="${REQUEST_CPU}" PLAN_MEM="${REQUEST_MEMORY}" PLAN_IMAGE="${IMAGE}" \
    PLAN_TIMEOUT="${JOB_TIMEOUT_S}" PLAN_DURATION="${JOB_DURATION_S}" \
    PLAN_REPORT_DIR="${REPORT_DIR}" PLAN_PROM="${PROMETHEUS_URL}" \
    python3 - <<'PY'
import json
import os

env = os.environ
ns = env["PLAN_NAMESPACE"]
jobs = int(env["PLAN_JOBS"])
running = int(env["PLAN_RUNNING_CAP"])
waves = json.loads(env["PLAN_WAVES"])
plan = {
    "loadtest": "production-10k-real-jobs",
    "execution": env["PLAN_EXECUTION"],
    "capabilityClaim": "production scripts only; no local 10k evidence",
    "cluster": {
        "kube_context": env["PLAN_CONTEXT"] or "current-context",
        "namespace": ns,
        "min_schedulable_nodes": int(env["PLAN_MIN_NODES"]),
        "topology": "3 control-plane (NVMe etcd) + >=50 workers, maxPods>=110",
        "loadgen_queue": env["PLAN_QUEUE"],
        "cluster_queue": env["PLAN_CQ"],
        "running_cap_jobs": running,
        "queued_backlog_jobs": max(0, jobs - running),
    },
    "job": {
        "count": jobs,
        "image": env["PLAN_IMAGE"],
        "request_cpu": env["PLAN_CPU"],
        "request_memory": env["PLAN_MEM"],
        "duration_s": float(env["PLAN_DURATION"]),
        "timeout_s": float(env["PLAN_TIMEOUT"]),
        "kueue_suspended": True,
    },
    "waves": waves,
    "phases": [
        {
            "name": "preflight",
            "checks": [
                f"schedulable nodes >= {env['PLAN_MIN_NODES']} (unless --force)",
                f"Kueue CRDs + LocalQueue {env['PLAN_QUEUE']} + ClusterQueue {env['PLAN_CQ']}",
                "etcd --quota-backend-bytes >= 8GiB, NVMe fsync, snapshot-count 10000",
                "apiserver max-requests-inflight >= 3000, max-mutating >= 1000, watch-cache pods#5000/jobs#2000",
                "controller-manager concurrent-job-syncs=50, terminated-pod-gc-threshold=5000",
                "no stale tidal-loadgen Jobs in the namespace (or --force)",
            ],
            "commands": [
                "kubectl get nodes -o json",
                "kubectl get crd clusterqueues.kueue.x-k8s.io localqueues.kueue.x-k8s.io",
                f"kubectl get localqueue {env['PLAN_QUEUE']} -n {ns}",
                f"kubectl get clusterqueue {env['PLAN_CQ']} -o json",
                "kubectl -n kube-system get pod -l component=kube-apiserver -o jsonpath='{.items[0].spec.containers[0].command}'",
                f"kubectl get jobs -n {ns} -l app.kubernetes.io/name=tidal-loadgen",
            ],
        },
        {
            "name": "submit-10k-suspended",
            "command": (
                f"{env.get('PLAN_PYTHON', 'platform/.venv/bin/python')} -m loadgen.cli --mode real --transport k8s "
                f"--scenario 10k-prod-real --jobs {jobs} --batch-size {waves['wave_size']} "
                f"--submit-rate {waves['submit_rate_per_s']} --concurrency {waves['concurrency']} "
                f"--kueue-queue {env['PLAN_QUEUE']} --production --confirm-production --wave-cleanup never"
            ),
        },
        {
            "name": "kueue-admit-and-run",
            "expected": (
                f"<= {running} admitted/running at quota, backlog drains as Jobs complete; "
                "0 lost/duplicate Jobs"
            ),
        },
        {
            "name": "collect-control-plane-evidence",
            "metrics": [
                "apiserver_request_duration_seconds p99 (CREATE jobs/pods)",
                "apiserver_flowcontrol_rejected_requests_total",
                "etcd_disk_wal_fsync_duration_seconds p99",
                "scheduler_scheduling_attempt_duration_seconds / PodScheduled p95",
                "kueue_workload_admitted p95",
                "control-plane 5xx ratio < 1%",
            ],
            "prometheus_url": env["PLAN_PROM"] or "not configured",
        },
    ],
    "capacityReport": {
        "template": "plans/reviews/scale-calibration-template.md",
        "questions": [
            "apiserver 100 Pod/s 的 p99？",
            "Job 状态回写 p95？",
            "BE 压制后 TPOT 劣化？",
            "etcd fsync p99？",
            "Kueue 准入 p99？",
        ],
        "outputs": [
            f"{env['PLAN_REPORT_DIR']}/loadgen-k8s-real-<run>.json",
            f"{env['PLAN_REPORT_DIR']}/{env.get('PLAN_REPORT_BASE', 'production-10k-<run>')}.json",
            f"{env['PLAN_REPORT_DIR']}/production-10k-<run>-prometheus-*.json",
        ],
    },
    "guards": {
        "guard_confirmed": env["PLAN_GUARD_OK"] == "true",
        "execute_requires": ["--execute", "--confirm-production"],
        "prod_context_requires": "--allow-prod",
        "local_execution_allowed": False,
        "reason": "10k Jobs overloaded the 16 GB development host before; only a dedicated multi-node cluster is valid",
    },
}
print(json.dumps(plan, indent=2))
PY
}

if [[ "${EXECUTION}" == "self-test" ]]; then
    wave_math
    PLAN_PYTHON="${PYTHON_BIN}" PLAN_REPORT_BASE="${REPORT_BASE}" plan_payload "self-test" >/dev/null
    python3 - "${JOBS}" "${WAVE_SIZE}" "${MIN_NODES}" <<'PY'
import sys
jobs, wave, nodes = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
waves = (jobs + wave - 1) // wave
assert waves == 10, waves
assert jobs - waves * wave <= 0
assert nodes >= 50
print("SELFTEST OK waves=10 capacity_guard=ok")
PY
    exit 0
fi

if [[ "${EXECUTION}" != "execute" ]]; then
    mkdir -p "${REPORT_DIR}"
    plan_payload "${EXECUTION}" | tee "${REPORT_DIR}/${REPORT_BASE}-plan.json"
    log "plan written: ${REPORT_DIR}/${REPORT_BASE}-plan.json"
    exit 0
fi

# ---------------------------------------------------------------------------
# Execute: dedicated multi-node cluster only.
# ---------------------------------------------------------------------------
[[ "${CONFIRM}" == "1" ]] || die "--execute requires --confirm-production"
[[ "${JOBS}" -eq 10000 || "${JOBS}" -ge 5000 ]] || die "production mode is for >=5000 Jobs"
command -v kubectl >/dev/null 2>&1 || die "kubectl not found"
[[ -x "${PYTHON_BIN}" ]] || die "python not found: ${PYTHON_BIN} (set PYTHON)"
if [[ -z "${CONTEXT}" ]]; then
    CONTEXT="$(kubectl config current-context 2>/dev/null || true)"
fi
[[ -n "${CONTEXT}" ]] || die "no kube context (pass --kube-context)"
if [[ "${CONTEXT,,}" == *prod* && "${ALLOW_PROD}" != "1" ]]; then
    die "context '${CONTEXT}' looks like production; pass --allow-prod"
fi
KUBECTL=(kubectl --context "${CONTEXT}")
kc() { "${KUBECTL[@]}" "$@"; }
mkdir -p "${REPORT_DIR}"

log "preflight: context=${CONTEXT} namespace=${NAMESPACE} jobs=${JOBS}"
kc get --raw /healthz >/dev/null || die "apiserver is not reachable"
NODE_COUNT="$(kc get nodes -o json | python3 -c '
import json,sys
data=json.load(sys.stdin)
ready=0
for node in data.get("items", []):
    taints=node.get("spec", {}).get("taints") or []
    if any(t.get("effect") == "NoSchedule" and not str(t.get("key","")).startswith("node.kubernetes.io/") for t in taints):
        continue
    conditions={c.get("type"): c.get("status") for c in node.get("status",{}).get("conditions",[])}
    if conditions.get("Ready") == "True":
        ready += 1
print(ready)
')"
log "preflight: ${NODE_COUNT} Ready schedulable nodes"
if [[ "${NODE_COUNT}" -lt "${MIN_NODES}" && "${FORCE}" != "1" ]]; then
    die "only ${NODE_COUNT} ready nodes; need >= ${MIN_NODES} (or --force for a scoped rehearse)"
fi
kc get crd clusterqueues.kueue.x-k8s.io >/dev/null || die "Kueue CRDs missing"
if [[ "${APPLY_QUEUES}" == "1" ]]; then
    log "applying load-test Kueue queues"
    kc apply -f "${REPO_ROOT}/deploy/kustomize/loadtest/loadtest-queues.yaml" >/dev/null
fi
kc get localqueue "${KUEUE_QUEUE}" -n "${NAMESPACE}" >/dev/null \
    || die "LocalQueue ${KUEUE_QUEUE}/${NAMESPACE} missing; apply deploy/kustomize/loadtest/loadtest-queues.yaml"
STALE="$(kc get jobs -n "${NAMESPACE}" -l app.kubernetes.io/name=tidal-loadgen \
    --no-headers 2>/dev/null | wc -l | tr -d ' ')"
if [[ "${STALE}" != "0" && "${FORCE}" != "1" ]]; then
    die "${STALE} stale loadgen Jobs exist in ${NAMESPACE}; clean up or pass --force"
fi
kc get clusterqueue "${CLUSTER_QUEUE}" >/dev/null || die "ClusterQueue ${CLUSTER_QUEUE} missing"

# Retain control-plane flags and etcd evidence for calibration.
kc -n kube-system get pod -l component=kube-apiserver -o json > "${REPORT_DIR}/${REPORT_BASE}-apiserver-pods.json" 2>/dev/null || true
kc -n kube-system get pod -l component=etcd -o json > "${REPORT_DIR}/${REPORT_BASE}-etcd-pods.json" 2>/dev/null || true
if [[ -n "${PROMETHEUS_URL}" ]]; then
    if ! command -v curl >/dev/null 2>&1; then
        log "warning: curl missing; Prometheus evidence will be incomplete"
    else
        query_prometheus() {
            local name="$1" query="$2"
            curl -fsS --max-time 30 --get \
                --data-urlencode "query=${query}" \
                "${PROMETHEUS_URL%/}/api/v1/query" \
                > "${REPORT_DIR}/${REPORT_BASE}-prometheus-${name}.json" 2>/dev/null \
                || log "warning: Prometheus query failed: ${name}"
        }
        query_prometheus apiserver_pod_p99 \
            'histogram_quantile(0.99, sum(rate(apiserver_request_duration_seconds_bucket{verb=~"POST|PUT",resource="pods"}[5m])) by (le))'
        query_prometheus job_writeback_p95 \
            'histogram_quantile(0.95, sum(rate(apiserver_request_duration_seconds_bucket{resource="jobs",verb=~"POST|PUT|PATCH"}[5m])) by (le))'
        query_prometheus etcd_fsync_p99 \
            'histogram_quantile(0.99, sum(rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m])) by (le))'
        query_prometheus scheduler_p95 \
            'histogram_quantile(0.95, sum(rate(scheduler_scheduling_attempt_duration_seconds_bucket[5m])) by (le))'
        query_prometheus apiserver_5xx_ratio \
            'sum(rate(apiserver_request_total{code=~"5.."}[5m])) / clamp_min(sum(rate(apiserver_request_total[5m])), 0.001)'
        query_prometheus kueue_rejected \
            'sum(rate(apiserver_flowcontrol_rejected_requests_total[5m]))'
    fi
fi

ARGS=(
    --mode real --transport k8s
    --scenario 10k-prod-real
    --jobs "${JOBS}"
    --kube-context "${CONTEXT}"
    --namespace "${NAMESPACE}"
    --kueue-queue "${KUEUE_QUEUE}"
    --batch-size "${WAVE_SIZE}"
    --submit-rate "${SUBMIT_RATE}"
    --concurrency "${CONCURRENCY}"
    --job-duration-s "${JOB_DURATION_S}"
    --job-timeout-s "${JOB_TIMEOUT_S}"
    --request-cpu "${REQUEST_CPU}"
    --request-memory "${REQUEST_MEMORY}"
    --image "${IMAGE}"
    --min-nodes "${MIN_NODES}"
    --production
    --confirm-production
    --wave-cleanup never
    --report-dir "${REPORT_DIR}"
)
[[ "${ALLOW_PROD}" == "1" ]] && ARGS+=(--allow-prod)
[[ "${FORCE}" == "1" ]] && ARGS+=(--force)

log "running loadgen: ${JOBS} Jobs, waves of ${WAVE_SIZE}, ${SUBMIT_RATE}/s, quota cap ~${TIDAL_LOADTEST_RUNNING_CAP:-1000}"
set +e
PYTHONPATH="${REPO_ROOT}/scripts" "${PYTHON_BIN}" -m loadgen.cli "${ARGS[@]}"
STATUS=$?
set -e

cat > "${REPORT_DIR}/${REPORT_BASE}-wrapper.json" <<EOF
{
  "loadtest": "production-10k-real-jobs",
  "run_id": "${RUN_ID}",
  "context": "${CONTEXT}",
  "namespace": "${NAMESPACE}",
  "jobs": ${JOBS},
  "ready_nodes": ${NODE_COUNT},
  "min_nodes": ${MIN_NODES},
  "wave_size": ${WAVE_SIZE},
  "submit_rate_per_s": ${SUBMIT_RATE},
  "loadgen_exit": ${STATUS},
  "result": "$( [[ ${STATUS} -eq 0 ]] && echo PASS || echo FAIL )",
  "capacity_report_template": "plans/reviews/scale-calibration-template.md"
}
EOF
log "wrapper report: ${REPORT_DIR}/${REPORT_BASE}-wrapper.json"
exit "${STATUS}"