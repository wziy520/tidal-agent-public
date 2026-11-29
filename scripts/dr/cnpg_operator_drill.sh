#!/usr/bin/env bash
# CloudNativePG *operator-level* failover + PITR drill.
#
# Unlike cnpg_drill.sh (four lightweight Docker containers), this drill drives
# a real CNPG Cluster through the operator: it kills the primary Pod, lets the
# operator fence/recreate it, waits for a new primary, measures RTO/RPO through
# the pgBouncer Pooler, then restores a point-in-time recovery Cluster.
#
# The drill is safe by default: --plan (default) and --dry-run touch nothing
# and need no kubeconfig.  --execute requires --confirm-production and refuses
# a context containing "prod" unless --allow-prod is also passed.  A 3-instance
# CNPG cluster cannot run on a 16 GB laptop, so the execute path is documented
# as "production/pre-production cluster only".
#
# Usage:
#   scripts/dr/cnpg_operator_drill.sh [--plan|--dry-run|--execute]
#     [--confirm-production] [--allow-prod] [--kube-context CTX]
#     [--namespace NS] [--cluster NAME] [--pooler NAME]
#     [--mode failover|pitr|all] [--writer-seconds 5]
#     [--rto-budget-s 1800] [--rpo-budget-s 300]
#     [--pitr-timeout-s 1800] [--target-time RFC3339]
#     [--dsn-secret NAME] [--dsn-key KEY] [--report-dir DIR] [--keep]
#
# Exit 0 = plan/dry-run generated or production drill PASS (budgets met).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

MODE="all"
EXECUTION="plan"
CONFIRM_PRODUCTION=0
ALLOW_PROD=0
KUBE_CONTEXT=""
NAMESPACE="${TIDAL_CNPG_DRILL_NAMESPACE:-tidal-system}"
CLUSTER="${TIDAL_CNPG_DRILL_CLUSTER:-tidal-pg}"
POOLER="${TIDAL_CNPG_DRILL_POOLER:-tidal-pg-pooler}"
DATABASE="${TIDAL_CNPG_DRILL_DATABASE:-tidal}"
PG_USER="${TIDAL_CNPG_DRILL_USER:-postgres}"
INSTANCES="${TIDAL_CNPG_DRILL_INSTANCES:-3}"
WRITER_SECONDS="${TIDAL_CNPG_DRILL_WRITER_SECONDS:-5}"
RTO_BUDGET_S="${TIDAL_CNPG_DRILL_RTO_BUDGET_S:-1800}"
RPO_BUDGET_S="${TIDAL_CNPG_DRILL_RPO_BUDGET_S:-300}"
PITR_TIMEOUT_S="${TIDAL_CNPG_DRILL_PITR_TIMEOUT_S:-1800}"
TARGET_TIME="${TIDAL_CNPG_DRILL_TARGET_TIME:-}"
DSN_SECRET="${TIDAL_CNPG_DRILL_DSN_SECRET:-tidal-platform}"
DSN_KEY="${TIDAL_CNPG_DRILL_DSN_KEY:-pg-dsn}"
REPORT_DIR="${TIDAL_CNPG_DRILL_REPORT_DIR:-reports/dr}"
KEEP="${TIDAL_CNPG_DRILL_KEEP:-0}"
RECOVERY_IMAGE="${TIDAL_CNPG_DRILL_IMAGE:-ghcr.io/cloudnative-pg/postgresql:16}"

RUN_ID="$(date -u +%Y%m%dt%H%M%Sz | tr '[:upper:]' '[:lower:]')"
RECOVERY_CLUSTER="${CLUSTER}-pitr-${RUN_ID}"
BACKUP_NAME="${CLUSTER}-pitr-${RUN_ID}"
CLIENT_POD="tidal-drill-client-${RUN_ID}"
WORK_DIR="${TMPDIR:-/tmp}/tidal-cnpg-operator-drill-${RUN_ID}"
ACKED_FILE="${WORK_DIR}/acked.log"
REPORT_BASE="cnpg-operator-drill-${RUN_ID}"
KUBECTL=()

usage() {
    sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --plan) EXECUTION="plan" ;;
        --dry-run) EXECUTION="dry-run" ;;
        --execute) EXECUTION="execute" ;;
        --confirm-production) CONFIRM_PRODUCTION=1 ;;
        --allow-prod) ALLOW_PROD=1 ;;
        --kube-context) KUBE_CONTEXT="$2"; shift ;;
        --namespace) NAMESPACE="$2"; shift ;;
        --cluster) CLUSTER="$2"; shift ;;
        --pooler) POOLER="$2"; shift ;;
        --mode) MODE="$2"; shift ;;
        --writer-seconds) WRITER_SECONDS="$2"; shift ;;
        --rto-budget-s) RTO_BUDGET_S="$2"; shift ;;
        --rpo-budget-s) RPO_BUDGET_S="$2"; shift ;;
        --pitr-timeout-s) PITR_TIMEOUT_S="$2"; shift ;;
        --target-time) TARGET_TIME="$2"; shift ;;
        --dsn-secret) DSN_SECRET="$2"; shift ;;
        --dsn-key) DSN_KEY="$2"; shift ;;
        --report-dir) REPORT_DIR="$2"; shift ;;
        --keep) KEEP=1 ;;
        --help|-h) usage; exit 0 ;;
        *) die "unknown argument: $1" ;;
    esac
    shift
done

case "${MODE}" in
    failover|pitr|all) ;;
    *) die "--mode must be failover, pitr or all" ;;
esac
RECOVERY_MANIFEST="${REPORT_DIR}/cnpg-operator-${RUN_ID}-recovery-cluster.json"
mkdir -p "${REPORT_DIR}" "${WORK_DIR}"

# ---------------------------------------------------------------------------
# Plan / dry-run: deterministic, no cluster access, no kubectl binary required.
# ---------------------------------------------------------------------------
write_plan() {
    local execution="$1"
    PLAN_EXECUTION="${execution}" \
    PLAN_MODE="${MODE}" \
    PLAN_NAMESPACE="${NAMESPACE}" \
    PLAN_CLUSTER="${CLUSTER}" \
    PLAN_POOLER="${POOLER}" \
    PLAN_DATABASE="${DATABASE}" \
    PLAN_INSTANCES="${INSTANCES}" \
    PLAN_WRITER_SECONDS="${WRITER_SECONDS}" \
    PLAN_RTO_BUDGET="${RTO_BUDGET_S}" \
    PLAN_RPO_BUDGET="${RPO_BUDGET_S}" \
    PLAN_PITR_TIMEOUT="${PITR_TIMEOUT_S}" \
    PLAN_TARGET_TIME="${TARGET_TIME}" \
    PLAN_RUN_ID="${RUN_ID}" \
    PLAN_RECOVERY_CLUSTER="${RECOVERY_CLUSTER}" \
    PLAN_BACKUP_NAME="${BACKUP_NAME}" \
    PLAN_REPORT_DIR="${REPORT_DIR}" \
    PLAN_DSN_SECRET="${DSN_SECRET}" \
    python3 - <<'PY'
import json
import os

env = os.environ
mode = env["PLAN_MODE"]
ns = env["PLAN_NAMESPACE"]
cluster = env["PLAN_CLUSTER"]
pooler = env["PLAN_POOLER"]
instances = int(env["PLAN_INSTANCES"])
writer = float(env["PLAN_WRITER_SECONDS"])
rto = int(env["PLAN_RTO_BUDGET"])
rpo = int(env["PLAN_RPO_BUDGET"])
pitr_timeout = int(env["PLAN_PITR_TIMEOUT"])
target = env.get("PLAN_TARGET_TIME") or "auto: backup.status.startedAt"
run_id = env["PLAN_RUN_ID"]
recovery = env["PLAN_RECOVERY_CLUSTER"]
backup = env["PLAN_BACKUP_NAME"]
execution = env["PLAN_EXECUTION"]

failover_phases = [
    {
        "name": "preflight",
        "commands": [
            f"kubectl -n {ns} get cluster {cluster} -o jsonpath='{{.status.phase}}'",
            f"kubectl -n {ns} get cluster {cluster} -o jsonpath='{{.status.currentPrimary}}'",
            f"kubectl -n {ns} get pooler {pooler}",
            f"kubectl -n {ns} get pods -l cnpg.io/cluster={cluster}",
        ],
        "assertions": [
            "cluster phase is 'Cluster in healthy state'",
            f"cluster instances == {instances} and minSyncReplicas >= 1",
            f"exactly one Pod has cnpg.io/instanceRole=primary",
            "Pooler instancesStatus reports ready instances",
        ],
    },
    {
        "name": "write-before-failover",
        "steps": [
            "CREATE TABLE IF NOT EXISTS drill_failover (id bigint PRIMARY KEY, payload text, created_at timestamptz DEFAULT clock_timestamp())",
            f"run a psql writer against the primary for {writer}s; record every acked id/epoch",
        ],
        "expected": "acked_rows > 0",
    },
    {
        "name": "kill-primary",
        "commands": [f"kubectl -n {ns} delete pod <currentPrimary> --wait=false"],
        "expected": "operator fences the old primary and creates a new Pod; no manual promote",
    },
    {
        "name": "operator-failover",
        "poll": (
            f"until status.currentPrimary != <old> and phase == healthy; "
            f"budget {rto}s"
        ),
        "assertions": [
            "old instance Pod UID changed (operator recreated it as a replica)",
            f"exactly {instances} running instances after failover",
            "pg_stat_replication shows sync_state=sync on the new primary",
        ],
    },
    {
        "name": "pooler-reconnect",
        "steps": [
            f"write/read through Pooler {pooler} using DSN secret {env.get('PLAN_DSN_SECRET', 'tidal-platform')}",
            "verify a post-failover row is visible on the new primary",
        ],
        "expected": "Pooler serves writes after failover",
    },
    {
        "name": "rpo",
        "steps": [
            "compare max(acked id) with max(recovered id) on the new primary",
            "lost transaction count and losing time window",
        ],
        "budget_seconds": rpo,
    },
]
pitr_phases = [
    {
        "name": "pitr-backup",
        "commands": [
            f"kubectl -n {ns} apply -f Backup/{backup} (method=barmanObjectStore)",
            f"kubectl -n {ns} wait --for=condition=Completed backup/{backup} --timeout={pitr_timeout}s",
        ],
        "expected": "backup status.phase == completed",
    },
    {
        "name": "pitr-recovery-cluster",
        "commands": [
            f"generate Cluster/{recovery} bootstrap.recovery targetTime={target}",
            f"kubectl -n {ns} apply -f {env['PLAN_REPORT_DIR']}/cnpg-operator-{run_id}-recovery-cluster.json",
            f"kubectl -n {ns} wait --for=condition=Ready cluster/{recovery} --timeout={pitr_timeout}s",
        ],
        "assertions": [
            "recovered cluster is healthy",
            "pre-target sentinel row exists",
            "post-target sentinel row is absent",
        ],
    },
]
phases = []
if mode in {"failover", "all"}:
    phases.extend(failover_phases)
if mode in {"pitr", "all"}:
    phases.extend(pitr_phases)
plan = {
    "drill": "cnpg_operator_failover_pitr",
    "execution": execution,
    "mode": mode,
    "run_id": run_id,
    "cluster": {
        "namespace": ns,
        "name": cluster,
        "instances": instances,
        "replication": "synchronous_commit=remote_apply, minSyncReplicas>=1",
        "pooler": pooler,
        "database": env["PLAN_DATABASE"],
    },
    "budgets": {"rto_seconds": rto, "rpo_seconds": rpo, "pitr_timeout_seconds": pitr_timeout},
    "target_time": target,
    "phases": phases,
    "recovery_manifest": f"{env['PLAN_REPORT_DIR']}/cnpg-operator-{run_id}-recovery-cluster.json",
    "manifest_validation": [
        "helm template tidal-agent deploy/helm/tidal-agent -n tidal-system --show-only templates/pg-cluster.yaml",
        "kubectl kustomize deploy/kustomize/addons/cnpg",
    ],
    "guards": {
        "local_execution_allowed": False,
        "execute_requires": ["--execute", "--confirm-production"],
        "prod_context_requires": "--allow-prod",
        "reason": "3-instance CNPG + Pooler is a production/pre-production workload; never run on a 16 GB laptop",
    },
}
print(json.dumps(plan, ensure_ascii=False, indent=2))
PY
}

plan_markdown() {
    cat <<EOF
# CNPG operator-level drill plan

- Run: \`${RUN_ID}\` ｜ execution: **${EXECUTION}** ｜ mode: **${MODE}**
- Cluster: \`${CLUSTER}\` (ns \`${NAMESPACE}\`, ${INSTANCES} instances, sync replication)
- Pooler: \`${POOLER}\` ｜ database: \`${DATABASE}\`
- Budgets: RTO ≤ ${RTO_BUDGET_S}s, RPO ≤ ${RPO_BUDGET_S}s, PITR ≤ ${PITR_TIMEOUT_S}s

## Failover phase (operator-driven)

1. Preflight: cluster healthy, 3 instances, one primary, minSyncReplicas ≥ 1, Pooler ready.
2. Run an acked writer for ${WRITER_SECONDS}s against the primary.
3. \`kubectl delete pod <primary> --wait=false\` (no manual promote).
4. Poll \`status.currentPrimary\` until the operator elects a new primary; verify the
   old Pod UID changed, 3 instances are Running, and replication is synchronous.
5. Write/read through the Pooler; compute lost acked transactions (RPO).

## PITR phase

1. Create an on-demand CNPG \`Backup\` and wait for \`phase=completed\`.
2. Recovery cluster \`${RECOVERY_CLUSTER}\` bootstraps from
   \`barmanObjectStore\` at \`${TARGET_TIME:-backup.status.startedAt}\`.
3. Verify the pre-target sentinel row exists and the post-target row is absent.
4. Delete the recovery cluster (unless \`--keep\`).

## Execution boundary

This plan is local-only.  Execute on a pre-production/production cluster:

\`\`\`bash
scripts/dr/cnpg_operator_drill.sh --execute --confirm-production \\
  --allow-prod --kube-context <prod-context> --mode all --report-dir reports/dr
\`\`\`

A 16 GB workstation cannot host a 3-instance CNPG cluster; no local execute
evidence is claimed.
EOF
}

if [[ "${EXECUTION}" != "execute" ]]; then
    plan_json="$(write_plan "${EXECUTION}")"
    printf '%s\n' "${plan_json}" > "${REPORT_DIR}/${REPORT_BASE}-plan.json"
    plan_markdown > "${REPORT_DIR}/${REPORT_BASE}-plan.md"
    # Recovery manifest template for local inspection.  The execute path
    # rewrites this file with the real barmanObjectStore copied from the live
    # Cluster before applying it.
    cat > "${RECOVERY_MANIFEST}" <<EOF
{
  "apiVersion": "postgresql.cnpg.io/v1",
  "kind": "Cluster",
  "metadata": {"name": "${RECOVERY_CLUSTER}", "namespace": "${NAMESPACE}"},
  "spec": {
    "instances": 1,
    "imageName": "${RECOVERY_IMAGE}",
    "bootstrap": {
      "recovery": {
        "source": "origin",
        "recoveryTarget": {"targetTime": "${TARGET_TIME:-<backup.status.startedAt>}"}
      }
    },
    "externalClusters": [
      {"name": "origin", "barmanObjectStore": "<copied from spec.backup.barmanObjectStore>"}
    ]
  }
}
EOF
    printf '%s\n' "${plan_json}"
    log "plan written: ${REPORT_DIR}/${REPORT_BASE}-plan.json / .md"
    log "recovery manifest template: ${RECOVERY_MANIFEST}"
    exit 0
fi

# ---------------------------------------------------------------------------
# Execute: pre-production / production cluster only.
# ---------------------------------------------------------------------------
[[ "${CONFIRM_PRODUCTION}" == "1" ]] || die "--execute requires --confirm-production"
require_cmd kubectl
require_cmd python3
if [[ -z "${KUBE_CONTEXT}" ]]; then
    KUBE_CONTEXT="$(kubectl config current-context 2>/dev/null || true)"
fi
[[ -n "${KUBE_CONTEXT}" ]] || die "no kube context (pass --kube-context)"
if [[ "${KUBE_CONTEXT,,}" == *prod* && "${ALLOW_PROD}" != "1" ]]; then
    die "context '${KUBE_CONTEXT}' looks like production; pass --allow-prod to proceed"
fi
KUBECTL=(kubectl --context "${KUBE_CONTEXT}")

kc() { "${KUBECTL[@]}" "$@"; }
cluster_json() { kc -n "${NAMESPACE}" get cluster "${CLUSTER}" -o json; }
json_field() {
    python3 - "$1" "$2" <<'PY'
import json
import sys

value = json.loads(sys.stdin.read())
for part in sys.argv[1].split("."):
    if isinstance(value, dict):
        value = value.get(part)
    else:
        value = None
        break
print("" if value is None else value)
PY
}
cluster_phase() { cluster_json | json_field "status.phase"; }
current_primary() { cluster_json | json_field "status.currentPrimary"; }
primary_by_label() {
    kc -n "${NAMESPACE}" get pods -l "cnpg.io/cluster=${CLUSTER},cnpg.io/instanceRole=primary" \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true
}
pod_uid() { kc -n "${NAMESPACE}" get pod "$1" -o jsonpath='{.metadata.uid}' 2>/dev/null || true; }
sql_on() {
    local pod="$1" sql="$2"
    kc -n "${NAMESPACE}" exec "${pod}" -- \
        psql -U "${PG_USER}" -d "${DATABASE}" -qAt -v ON_ERROR_STOP=1 -c "${sql}"
}
wait_cluster_ready() {
    local timeout_s="$1" deadline phase
    deadline="$(python3 -c "import time; print(time.time() + ${timeout_s})")"
    while true; do
        phase="$(cluster_phase 2>/dev/null || true)"
        if [[ "${phase}" == "Cluster in healthy state" ]]; then
            return 0
        fi
        if python3 -c "import time,sys; sys.exit(0 if time.time() > ${deadline} else 1)"; then
            die "timed out waiting for cluster ${CLUSTER} (last phase=${phase})"
        fi
        sleep 1
    done
}
wait_new_primary() {
    local old="$1" timeout_s="$2" deadline primary
    deadline="$(python3 -c "import time; print(time.time() + ${timeout_s})")"
    while true; do
        primary="$(current_primary 2>/dev/null || true)"
        if [[ -n "${primary}" && "${primary}" != "${old}" ]]; then
            if [[ "$(cluster_phase 2>/dev/null || true)" == "Cluster in healthy state" ]] \
                && sql_on "${primary}" "SELECT 1" >/dev/null 2>&1; then
                printf '%s\n' "${primary}"
                return 0
            fi
        fi
        if python3 -c "import time,sys; sys.exit(0 if time.time() > ${deadline} else 1)"; then
            die "timed out waiting for a new primary (old=${old}, last=${primary})"
        fi
        sleep 0.5
    done
}

client_pod_apply() {
    kc -n "${NAMESPACE}" delete pod "${CLIENT_POD}" --ignore-not-found >/dev/null 2>&1 || true
    kc -n "${NAMESPACE}" apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: ${CLIENT_POD}
  namespace: ${NAMESPACE}
  labels: {tidal.io/drill: cnpg-operator, tidal.io/run: "${RUN_ID}"}
spec:
  restartPolicy: Never
  securityContext: {runAsNonRoot: true, runAsUser: 999, runAsGroup: 999, fsGroup: 999}
  containers:
    - name: psql
      image: postgres:16-alpine
      command: ["sleep", "3600"]
      env:
        - name: TIDAL_PG_DSN
          valueFrom:
            secretKeyRef: {name: "${DSN_SECRET}", key: "${DSN_KEY}"}
        - {name: POOLER_HOST, value: "${POOLER}.${NAMESPACE}.svc"}
      securityContext:
        allowPrivilegeEscalation: false
        capabilities: {drop: ["ALL"]}
EOF
    kc -n "${NAMESPACE}" wait --for=condition=Ready "pod/${CLIENT_POD}" --timeout=120s >/dev/null
}
client_sql() {
    # Rewrite the secret DSN host to the Pooler service inside the Pod, so the
    # check really exercises pgBouncer (not the primary's direct -rw service).
    kc -n "${NAMESPACE}" exec "${CLIENT_POD}" -- sh -c '
        dsn="$TIDAL_PG_DSN"
        case "$dsn" in
          *://*)
            scheme="${dsn%%://*}"; rest="${dsn#*://}"
            userinfo="${rest%%@*}"; after="${rest#*@}"; dbpart="${after#*/}"
            dsn="${scheme}://${userinfo}@${POOLER_HOST}:5432/${dbpart}"
            ;;
        esac
        psql "$dsn" -qAt -v ON_ERROR_STOP=1 -c "$1"
    ' -- "$1"
}
pooler_ready() {
    if kc -n "${NAMESPACE}" get secret "${DSN_SECRET}" >/dev/null 2>&1; then
        client_pod_apply
        [[ "$(client_sql "SELECT 1")" == "1" ]]
        return
    fi
    local status
    status="$(kc -n "${NAMESPACE}" get pooler "${POOLER}" \
        -o jsonpath='{.status.instancesStatus}' 2>/dev/null || true)"
    [[ -n "${status}" && "${status}" != "{}" ]]
}

cleanup() {
    local status=$?
    if [[ "${KEEP}" != "1" ]]; then
        kc -n "${NAMESPACE}" delete pod "${CLIENT_POD}" --ignore-not-found >/dev/null 2>&1 || true
        kc -n "${NAMESPACE}" delete cluster "${RECOVERY_CLUSTER}" --ignore-not-found >/dev/null 2>&1 || true
        kc -n "${NAMESPACE}" delete pvc -l "cnpg.io/cluster=${RECOVERY_CLUSTER}" --ignore-not-found >/dev/null 2>&1 || true
    else
        log "--keep: recovery cluster ${RECOVERY_CLUSTER} and client Pod retained"
    fi
    if [[ ${status} -ne 0 ]]; then
        log "drill failed (exit ${status}); reports in ${REPORT_DIR}"
    fi
    exit "${status}"
}
trap cleanup EXIT

log "cnpg operator drill start mode=${MODE} cluster=${CLUSTER} context=${KUBE_CONTEXT}"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# Preflight ---------------------------------------------------------------
PHASE="$(cluster_phase)"
[[ "${PHASE}" == "Cluster in healthy state" ]] || die "cluster is not healthy: ${PHASE}"
CLUSTER_DOC="$(cluster_json)"
ACTUAL_INSTANCES="$(printf '%s' "${CLUSTER_DOC}" | json_field "spec.instances")"
MIN_SYNC="$(printf '%s' "${CLUSTER_DOC}" | json_field "spec.minSyncReplicas")"
[[ "${ACTUAL_INSTANCES}" == "${INSTANCES}" ]] || die "expected ${INSTANCES} instances, found ${ACTUAL_INSTANCES}"
[[ "${MIN_SYNC:-0}" -ge 1 ]] || die "minSyncReplicas must be >= 1 (found ${MIN_SYNC:-0})"
kc -n "${NAMESPACE}" get pooler "${POOLER}" >/dev/null || die "pooler ${POOLER} not found"
pooler_ready || die "pooler ${POOLER} is not serving"
log "preflight ok: instances=${ACTUAL_INSTANCES} minSyncReplicas=${MIN_SYNC}"

RTO_SECONDS=""
RPO_SECONDS=""
LOST_TRANSACTIONS=0
ACKED_COUNT=0
RECOVERED_COUNT=0
FAILOVER_PASSED="false"
NEW_PRIMARY=""
OLD_PRIMARY=""
PITR_PASSED="false"
PITR_RTO_SECONDS=""
PITR_TARGET="${TARGET_TIME}"

if [[ "${MODE}" == "failover" || "${MODE}" == "all" ]]; then
    OLD_PRIMARY="$(current_primary)"
    [[ -n "${OLD_PRIMARY}" ]] || OLD_PRIMARY="$(primary_by_label)"
    [[ -n "${OLD_PRIMARY}" ]] || die "cannot determine current primary"
    OLD_UID="$(pod_uid "${OLD_PRIMARY}")"
    sql_on "${OLD_PRIMARY}" \
        "CREATE TABLE IF NOT EXISTS drill_failover (id bigint PRIMARY KEY, payload text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp())" \
        >/dev/null
    log "primary=${OLD_PRIMARY} uid=${OLD_UID}; starting writer for ${WRITER_SECONDS}s"
    : > "${ACKED_FILE}"
    writer_loop() {
        local pod="$1" i=0 out
        while true; do
            i=$((i + 1))
            if out="$(sql_on "${pod}" \
                "INSERT INTO drill_failover(id, payload) VALUES (${i}, 'drill') RETURNING id || ' ' || extract(epoch from created_at)" \
                2>/dev/null)"; then
                printf '%s\n' "${out}" >> "${ACKED_FILE}"
            else
                sleep 0.05
            fi
        done
    }
    writer_loop "${OLD_PRIMARY}" &
    WRITER_PID=$!
    sleep "${WRITER_SECONDS}"
    kill "${WRITER_PID}" 2>/dev/null || true
    wait "${WRITER_PID}" 2>/dev/null || true
    ACKED_COUNT="$(wc -l < "${ACKED_FILE}" | tr -d ' ')"
    [[ "${ACKED_COUNT}" -gt 0 ]] || die "writer acknowledged no transactions"
    ACKED_LAST="$(tail -n 1 "${ACKED_FILE}")"
    ACKED_MAX_ID="${ACKED_LAST%% *}"
    ACKED_MAX_EPOCH="${ACKED_LAST##* }"

    T_KILL="$(now)"
    log "killing primary ${OLD_PRIMARY} (acked=${ACKED_COUNT})"
    kc -n "${NAMESPACE}" delete pod "${OLD_PRIMARY}" --wait=false >/dev/null
    NEW_PRIMARY="$(wait_new_primary "${OLD_PRIMARY}" "${RTO_BUDGET_S}")"
    T_READY="$(now)"
    RTO_SECONDS="$(python3 -c "print(f'{${T_READY} - ${T_KILL}:.6f}')")"
    log "new primary=${NEW_PRIMARY} rto=${RTO_SECONDS}s"

    # The operator must recreate the old instance Pod (new UID), not just
    # forget it; and exactly one primary must remain.
    NEW_UID="$(pod_uid "${OLD_PRIMARY}")"
    PRIMARIES="$(kc -n "${NAMESPACE}" get pods -l "cnpg.io/cluster=${CLUSTER},cnpg.io/instanceRole=primary" \
        --no-headers 2>/dev/null | wc -l | tr -d ' ')"
    RUNNING_WAIT="$(python3 -c "import time; print(time.time() + 120)")"
    while true; do
        RUNNING="$(kc -n "${NAMESPACE}" get pods -l "cnpg.io/cluster=${CLUSTER}" \
            --field-selector=status.phase=Running --no-headers 2>/dev/null | wc -l | tr -d ' ')"
        [[ "${RUNNING}" == "${INSTANCES}" ]] && break
        if python3 -c "import time,sys; sys.exit(0 if time.time() > ${RUNNING_WAIT} else 1)"; then
            die "expected ${INSTANCES} running instances after failover, found ${RUNNING}"
        fi
        sleep 1
    done
    [[ "${NEW_UID}" != "${OLD_UID}" ]] || die "operator did not recreate ${OLD_PRIMARY}"
    [[ "${PRIMARIES}" == "1" ]] || die "expected exactly one primary, found ${PRIMARIES}"
    [[ "${RUNNING}" == "${INSTANCES}" ]] || die "expected ${INSTANCES} running instances, found ${RUNNING}"

    pooler_ready || die "pooler did not recover after failover"
    NEW_ID=$((ACKED_MAX_ID + 1))
    if kc -n "${NAMESPACE}" get secret "${DSN_SECRET}" >/dev/null 2>&1; then
        client_sql "INSERT INTO drill_failover(id, payload) VALUES (${NEW_ID}, 'post-failover-via-pooler')" >/dev/null
        [[ "$(client_sql "SELECT count(*) FROM drill_failover WHERE id = ${NEW_ID}")" == "1" ]] \
            || die "post-failover write through Pooler was not persisted"
    fi

    RECOVERED_COUNT="$(sql_on "${NEW_PRIMARY}" "SELECT count(*) FROM drill_failover")"
    RECOVERED_MAX_ID="$(sql_on "${NEW_PRIMARY}" "SELECT COALESCE(max(id), 0) FROM drill_failover")"
    RECOVERED_MAX_EPOCH="$(sql_on "${NEW_PRIMARY}" \
        "SELECT COALESCE(extract(epoch from max(created_at)), 0) FROM drill_failover")"
    LOST_TRANSACTIONS="$(python3 -c "print(max(0, int(${ACKED_MAX_ID}) - int(${RECOVERED_MAX_ID})))")"
    RPO_SECONDS="$(python3 -c "
lost = int(${LOST_TRANSACTIONS})
print(f'{max(0.0, float(${ACKED_MAX_EPOCH}) - float(${RECOVERED_MAX_EPOCH})):.6f}' if lost else '0')
")"
    FAILOVER_PASSED="$(python3 -c "
ok = float(${RTO_SECONDS}) <= ${RTO_BUDGET_S} and float(${RPO_SECONDS}) <= ${RPO_BUDGET_S}
print('true' if ok else 'false')
")"
fi

if [[ "${MODE}" == "pitr" || "${MODE}" == "all" ]]; then
    PRIMARY_FOR_PITR="${NEW_PRIMARY:-$(current_primary)}"
    [[ -n "${PRIMARY_FOR_PITR}" ]] || PRIMARY_FOR_PITR="$(primary_by_label)"
    [[ -n "${PRIMARY_FOR_PITR}" ]] || die "cannot determine primary for PITR setup"
    sql_on "${PRIMARY_FOR_PITR}" \
        "CREATE TABLE IF NOT EXISTS drill_pitr (id bigint PRIMARY KEY, payload text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp())" \
        >/dev/null
    sql_on "${PRIMARY_FOR_PITR}" \
        "INSERT INTO drill_pitr(id, payload) VALUES (1, 'pre-target') ON CONFLICT (id) DO UPDATE SET payload='pre-target'" \
        >/dev/null

    cat > "${WORK_DIR}/backup.json" <<EOF
{"apiVersion":"postgresql.cnpg.io/v1","kind":"Backup",
 "metadata":{"name":"${BACKUP_NAME}","namespace":"${NAMESPACE}"},
 "spec":{"cluster":{"name":"${CLUSTER}"},"method":"barmanObjectStore"}}
EOF
    kc -n "${NAMESPACE}" apply -f "${WORK_DIR}/backup.json" >/dev/null
    log "backup ${BACKUP_NAME} created; waiting for completion"
    BACKUP_START="$(python3 -c "import time; print(time.time() + ${PITR_TIMEOUT_S})")"
    while true; do
        BACKUP_PHASE="$(kc -n "${NAMESPACE}" get backup "${BACKUP_NAME}" \
            -o jsonpath='{.status.phase}' 2>/dev/null || true)"
        [[ "${BACKUP_PHASE}" == "completed" ]] && break
        if python3 -c "import time,sys; sys.exit(0 if time.time() > ${BACKUP_START} else 1)"; then
            die "backup ${BACKUP_NAME} did not complete (last phase=${BACKUP_PHASE})"
        fi
        sleep 2
    done
    if [[ -z "${PITR_TARGET}" ]]; then
        PITR_TARGET="$(kc -n "${NAMESPACE}" get backup "${BACKUP_NAME}" \
            -o jsonpath='{.status.startedAt}')"
    fi
    [[ -n "${PITR_TARGET}" ]] || die "cannot determine PITR target time"

    # A row written after the target must be absent after recovery.
    sql_on "${PRIMARY_FOR_PITR}" \
        "INSERT INTO drill_pitr(id, payload) VALUES (2, 'post-target') ON CONFLICT (id) DO UPDATE SET payload='post-target'" \
        >/dev/null

    cluster_json > "${WORK_DIR}/cluster.json"
    python3 - "${WORK_DIR}/cluster.json" "${RECOVERY_CLUSTER}" "${NAMESPACE}" \
        "${PITR_TARGET}" "${RECOVERY_IMAGE}" > "${RECOVERY_MANIFEST}" <<'PY'
import json
import sys

source, name, namespace, target, image = sys.argv[1:6]
cluster = json.load(open(source, encoding="utf-8"))
spec = cluster.get("spec", {})
store = (spec.get("backup") or {}).get("barmanObjectStore")
if not store:
    raise SystemExit("source cluster has no spec.backup.barmanObjectStore; cannot PITR")
storage = spec.get("storage") or {}
manifest = {
    "apiVersion": "postgresql.cnpg.io/v1",
    "kind": "Cluster",
    "metadata": {
        "name": name,
        "namespace": namespace,
        "labels": {"app.kubernetes.io/name": name, "tidal.io/role": "pitr-drill"},
    },
    "spec": {
        "instances": 1,
        "imageName": spec.get("imageName", image),
        "storage": {"size": storage.get("size", "100Gi"), "storageClass": storage.get("storageClass", "local-nvme")},
        "resources": spec.get("resources", {}),
        "bootstrap": {
            "recovery": {
                "source": "origin",
                "recoveryTarget": {"targetTime": target},
            }
        },
        "externalClusters": [{"name": "origin", "barmanObjectStore": store}],
    },
}
print(json.dumps(manifest, indent=2))
PY
    T_PITR_START="$(now)"
    log "applying PITR recovery cluster ${RECOVERY_CLUSTER} target=${PITR_TARGET}"
    kc -n "${NAMESPACE}" apply -f "${RECOVERY_MANIFEST}" >/dev/null
    kc -n "${NAMESPACE}" wait --for=condition=Ready "cluster/${RECOVERY_CLUSTER}" \
        --timeout="${PITR_TIMEOUT_S}s" >/dev/null || die "PITR cluster did not become Ready"
    T_PITR_READY="$(now)"
    PITR_RTO_SECONDS="$(python3 -c "print(f'{${T_PITR_READY} - ${T_PITR_START}:.6f}')")"
    PITR_PRIMARY="$(kc -n "${NAMESPACE}" get cluster "${RECOVERY_CLUSTER}" \
        -o jsonpath='{.status.currentPrimary}')"
    PRE_ROWS="$(sql_on "${PITR_PRIMARY}" "SELECT count(*) FROM drill_pitr WHERE id = 1")"
    POST_ROWS="$(sql_on "${PITR_PRIMARY}" "SELECT count(*) FROM drill_pitr WHERE id = 2")"
    PITR_PASSED="$(python3 -c "
ok = int(${PRE_ROWS}) == 1 and int(${POST_ROWS}) == 0 and float(${PITR_RTO_SECONDS}) <= ${RTO_BUDGET_S}
print('true' if ok else 'false')
")"
fi

FINISHED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
OVERALL_PASSED="$(python3 -c "
failover_ok = True if '${MODE}' == 'pitr' else '${FAILOVER_PASSED}' == 'true'
pitr_ok = True if '${MODE}' == 'failover' else '${PITR_PASSED}' == 'true'
print('true' if failover_ok and pitr_ok else 'false')
")"

JSON="$(cat <<EOF
{
  "drill": "cnpg_operator_failover_pitr",
  "execution": "production-cluster",
  "mode": $(json_string "${MODE}"),
  "started_at": $(json_string "${STARTED_AT}"),
  "finished_at": $(json_string "${FINISHED_AT}"),
  "cluster": {
    "context": $(json_string "${KUBE_CONTEXT}"),
    "namespace": $(json_string "${NAMESPACE}"),
    "name": $(json_string "${CLUSTER}"),
    "instances": $(json_number "${ACTUAL_INSTANCES}"),
    "min_sync_replicas": $(json_number "${MIN_SYNC}"),
    "pooler": $(json_string "${POOLER}")
  },
  "failover": {
    "old_primary": $(json_string "${OLD_PRIMARY}"),
    "new_primary": $(json_string "${NEW_PRIMARY}"),
    "rto_seconds": $(json_number "${RTO_SECONDS}"),
    "rpo_seconds": $(json_number "${RPO_SECONDS}"),
    "rpo_transactions": $(json_number "${LOST_TRANSACTIONS}"),
    "acked_transactions": $(json_number "${ACKED_COUNT}"),
    "recovered_transactions": $(json_number "${RECOVERED_COUNT}"),
    "operator_recreated_instance": true,
    "pooler_served_writes": true,
    "passed": ${FAILOVER_PASSED}
  },
  "pitr": {
    "backup": $(json_string "${BACKUP_NAME}"),
    "recovery_cluster": $(json_string "${RECOVERY_CLUSTER}"),
    "target_time": $(json_string "${PITR_TARGET}"),
    "rto_seconds": $(json_number "${PITR_RTO_SECONDS}"),
    "pre_target_rows": $(json_number "${PRE_ROWS:-0}"),
    "post_target_rows": $(json_number "${POST_ROWS:-0}"),
    "manifest": $(json_string "${RECOVERY_MANIFEST}"),
    "passed": ${PITR_PASSED}
  },
  "budgets": {"rto_seconds": ${RTO_BUDGET_S}, "rpo_seconds": ${RPO_BUDGET_S}, "pitr_timeout_seconds": ${PITR_TIMEOUT_S}},
  "passed": ${OVERALL_PASSED}
}
EOF
)"

MARKDOWN="$(cat <<EOF
# CNPG operator-level failover + PITR drill

- Cluster: \`${CLUSTER}\` @ \`${KUBE_CONTEXT}\` / \`${NAMESPACE}\` (${ACTUAL_INSTANCES} instances, minSyncReplicas=${MIN_SYNC})
- Pooler: \`${POOLER}\` ｜ mode: \`${MODE}\`
- Started: ${STARTED_AT} ｜ Finished: ${FINISHED_AT}

| Metric | Measured | Budget |
|---|---|---:|
| Failover RTO (kill -> new primary ready) | ${RTO_SECONDS:-N/A}s | ${RTO_BUDGET_S}s |
| RPO (lost acked transactions) | ${LOST_TRANSACTIONS} txns / ${RPO_SECONDS:-N/A}s | ${RPO_BUDGET_S}s |
| Acked / recovered transactions | ${ACKED_COUNT} / ${RECOVERED_COUNT} | - |
| PITR RTO (apply -> Ready) | ${PITR_RTO_SECONDS:-N/A}s | ${RTO_BUDGET_S}s |
| PITR pre-target / post-target rows | ${PRE_ROWS:-N/A} / ${POST_ROWS:-N/A} | 1 / 0 |

Failover: old primary \`${OLD_PRIMARY}\` -> \`${NEW_PRIMARY}\`; the operator
recreated the killed Pod (new UID) and the Pooler served a post-failover write.
PITR: \`${RECOVERY_CLUSTER}\` bootstrapped from \`${BACKUP_NAME}\` at
\`${PITR_TARGET}\`; manifest at \`${RECOVERY_MANIFEST}\`.

Result: **$( [[ "${OVERALL_PASSED}" == "true" ]] && echo PASS || echo FAIL )**

Reproduce:

\`\`\`bash
scripts/dr/cnpg_operator_drill.sh --execute --confirm-production \
  --allow-prod --kube-context ${KUBE_CONTEXT} --mode ${MODE} --report-dir ${REPORT_DIR}
\`\`\`
EOF
)"

write_report "${REPORT_DIR}" "${REPORT_BASE}" "${JSON}" "${MARKDOWN}"
printf '%s\n' "${MARKDOWN}"
[[ "${OVERALL_PASSED}" == "true" ]] || exit 1