#!/usr/bin/env bash
# Real PostgreSQL streaming-replication failover drill.
#
# Topology (all real containers):
#   writer -> pg-primary (archive_mode=on) -> wal-stage volume -> MinIO
#                     |  streaming replication
#                     v
#                 pg-replica  -- SIGKILL primary -> pg_ctl promote -> verify
#
# The writer records every client-acknowledged commit in a shared volume.  After
# promotion the highest replicated id is compared with the highest acknowledged
# id, giving real RPO (lost committed transactions).  RTO is measured from the
# primary SIGKILL to the promoted replica accepting writes.
#
# Usage:
#   scripts/dr/pg_failover_drill.sh [--sync] [--report-dir reports/dr] [--keep]
#                                   [--writer-seconds 8] [--prefix tidal-dr-fo]
#
# Exit code 0 means RTO <= 30 min and RPO <= 5 min (runbook section 10.7).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

PREFIX="${TIDAL_DR_PREFIX:-tidal-dr-fo}"
NETWORK="${TIDAL_DR_NETWORK:-tidal-dr-net}"
REPORT_DIR="${TIDAL_DR_REPORT_DIR:-reports/dr}"
REPORT_NAME="${TIDAL_DR_REPORT_NAME:-pg-failover}"
KEEP="${TIDAL_DR_KEEP:-0}"
WRITER_SECONDS="${TIDAL_DR_WRITER_SECONDS:-8}"
SYNC_MODE="async"
RTO_BUDGET_S=1800
RPO_BUDGET_S=300
BUCKET="dr-wal"

usage() {
    sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --sync) SYNC_MODE="sync" ;;
        --async) SYNC_MODE="async" ;;
        --report-dir) REPORT_DIR="$2"; shift ;;
        --prefix) PREFIX="$2"; shift ;;
        --writer-seconds) WRITER_SECONDS="$2"; shift ;;
        --keep) KEEP=1 ;;
        --help|-h) usage; exit 0 ;;
        *) die "unknown argument: $1" ;;
    esac
    shift
done

if [[ "${SYNC_MODE}" == "sync" && "${REPORT_NAME}" == "pg-failover" ]]; then
    REPORT_NAME="pg-failover-sync"
fi

PRIMARY="${PREFIX}-primary"
REPLICA="${PREFIX}-replica"
MINIO="${PREFIX}-minio"
SHIPPER="${PREFIX}-shipper"
WRITER="${PREFIX}-writer"
STAGE_VOLUME="${PREFIX}-walstage"
EVIDENCE_VOLUME="${PREFIX}-evidence"

cleanup() {
    local status
    status=$?
    if [[ ${status} -ne 0 ]]; then
        log "drill failed (exit ${status}); run --keep for post-mortem containers"
    fi
    cleanup_prefix "${PREFIX}" "${KEEP}"
    exit "${status}"
}
trap cleanup EXIT

require_cmd docker
require_cmd curl
require_cmd python3

ensure_base_images
ensure_minio_image
network_ensure "${NETWORK}"
reset_prefix "${PREFIX}"

log "failover drill mode=${SYNC_MODE} prefix=${PREFIX} writer_seconds=${WRITER_SECONDS}"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

start_minio "${MINIO}" "${NETWORK}" "${BUCKET}"
start_primary "${PRIMARY}" "${NETWORK}" "${STAGE_VOLUME}" "${SYNC_MODE}"
start_wal_shipper "${SHIPPER}" "${NETWORK}" "${MINIO}" "${BUCKET}" "${STAGE_VOLUME}"

psql_q "${PRIMARY}" "CREATE ROLE ${REPL_USER} WITH REPLICATION LOGIN PASSWORD '${REPL_PASSWORD}'" >/dev/null
psql_q "${PRIMARY}" "CREATE TABLE drill_failover (id bigint PRIMARY KEY, payload text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp())" >/dev/null
psql_q "${PRIMARY}" "CREATE TABLE drill_meta (k text PRIMARY KEY, v text NOT NULL)" >/dev/null

start_replica "${REPLICA}" "${PRIMARY}" "${NETWORK}"
wait_for_streaming "${PRIMARY}" 120
if [[ "${SYNC_MODE}" == "sync" ]]; then
    log "activating synchronous replication (remote_apply)"
    psql_q "${PRIMARY}" "ALTER SYSTEM SET synchronous_standby_names = '*'" >/dev/null
    psql_q "${PRIMARY}" "SELECT pg_reload_conf()" >/dev/null
    wait_for_sql "${PRIMARY}" "SELECT sync_state FROM pg_stat_replication LIMIT 1" "sync" 60
fi
sleep 1

WAL_LSN_BEFORE="$(psql_q "${PRIMARY}" "SELECT pg_current_wal_lsn()")"
REPL_STATE="$(psql_q "${PRIMARY}" "SELECT COALESCE(state, 'none') FROM pg_stat_replication LIMIT 1")"
SYNC_STATE="$(psql_q "${PRIMARY}" "SELECT COALESCE(sync_state, 'async') FROM pg_stat_replication LIMIT 1")"

log "streaming established (${SYNC_STATE}); starting writer for ${WRITER_SECONDS}s"
docker volume create "${EVIDENCE_VOLUME}" >/dev/null
docker run -d --name "${WRITER}" --network "${NETWORK}" \
    -e "PGPASSWORD=${PG_PASSWORD}" \
    -v "${EVIDENCE_VOLUME}:/evidence" \
    --entrypoint /bin/bash \
    "${PG_IMAGE}" -c '
        set -u
        primary="$1"; user="$2"; db="$3"
        i=0
        while true; do
            i=$((i+1))
            if out=$(psql -h "${primary}" -U "${user}" -d "${db}" -qAt -v ON_ERROR_STOP=1 \
                -c "INSERT INTO drill_failover(id, payload) VALUES (${i}, repeat(chr(120), 200)) RETURNING id || chr(32) || extract(epoch from created_at)" 2>/dev/null); then
                printf "%s\n" "${out}" >> /evidence/acked.log
            else
                sleep 0.05
            fi
        done
    ' -- "${PRIMARY}" "${PG_USER}" "${PG_DB}" >/dev/null

sleep "${WRITER_SECONDS}"

LAG_BYTES="$(psql_q "${PRIMARY}" "SELECT COALESCE(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn), 0)::bigint FROM pg_stat_replication LIMIT 1" || echo 0)"
REPL_STATE="$(psql_q "${PRIMARY}" "SELECT COALESCE(state, 'none') FROM pg_stat_replication LIMIT 1" || echo none)"
SYNC_STATE="$(psql_q "${PRIMARY}" "SELECT COALESCE(sync_state, 'async') FROM pg_stat_replication LIMIT 1" || echo async)"
ACKED_PRE_KILL="$(docker run --rm -v "${EVIDENCE_VOLUME}:/evidence" "${ALPINE_IMAGE}" \
    sh -c 'if [ -f /evidence/acked.log ]; then wc -l < /evidence/acked.log | tr -d " "; else echo 0; fi')"

T_KILL="$(now)"
log "SIGKILL primary (acked=${ACKED_PRE_KILL}, lag=${LAG_BYTES}B, state=${REPL_STATE}/${SYNC_STATE})"
docker kill "${PRIMARY}" >/dev/null
docker stop -t 0 "${WRITER}" >/dev/null 2>&1 || true

ACKED_LAST="$(docker run --rm -v "${EVIDENCE_VOLUME}:/evidence" "${ALPINE_IMAGE}" \
    sh -c 'tail -n 1 /evidence/acked.log 2>/dev/null || true')"
[[ -n "${ACKED_LAST}" ]] || die "writer acknowledged no transactions"
ACKED_MAX_ID="${ACKED_LAST%% *}"
ACKED_MAX_EPOCH="${ACKED_LAST##* }"
ACKED_COUNT="$(docker run --rm -v "${EVIDENCE_VOLUME}:/evidence" "${ALPINE_IMAGE}" \
    sh -c 'wc -l < /evidence/acked.log | tr -d " "')"

log "promoting replica"
docker exec -u postgres "${REPLICA}" pg_ctl promote -D /var/lib/postgresql/data >/dev/null
wait_for_sql "${REPLICA}" "SELECT pg_is_in_recovery()" "f" 120
T_PROMOTED="$(now)"
RTO_SECONDS="$(python3 -c "print(f'{${T_PROMOTED} - ${T_KILL}:.6f}')")"

RECOVERED_MAX_ID="$(psql_q "${REPLICA}" "SELECT COALESCE(max(id), 0) FROM drill_failover")"
RECOVERED_MAX_EPOCH="$(psql_q "${REPLICA}" "SELECT COALESCE(extract(epoch from max(created_at)), 0) FROM drill_failover")"
RECOVERED_COUNT="$(psql_q "${REPLICA}" "SELECT count(*) FROM drill_failover")"

LOST_TRANSACTIONS="$(python3 -c "print(max(0, int(${ACKED_MAX_ID}) - int(${RECOVERED_MAX_ID})))")"
RPO_SECONDS="$(python3 -c "
lost = int(${LOST_TRANSACTIONS})
print(f'{max(0.0, float(${ACKED_MAX_EPOCH}) - float(${RECOVERED_MAX_EPOCH})):.6f}' if lost else '0')
")"

NEW_ID="$(python3 -c "print(int(${RECOVERED_MAX_ID}) + 1)")"
psql_q "${REPLICA}" "INSERT INTO drill_failover(id, payload) VALUES (${NEW_ID}, 'post-promote')" >/dev/null
POST_WRITE_COUNT="$(psql_q "${REPLICA}" "SELECT count(*) FROM drill_failover WHERE id = ${NEW_ID}")"
[[ "${POST_WRITE_COUNT}" == "1" ]] || die "promoted replica rejected a new write"

PASSED="$(python3 -c "
ok = float(${RTO_SECONDS}) <= ${RTO_BUDGET_S} and float(${RPO_SECONDS}) <= ${RPO_BUDGET_S} and int(${RECOVERED_MAX_ID}) > 0
print('true' if ok else 'false')
")"
FINISHED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

JSON="$(cat <<EOF
{
  "drill": "pg_streaming_failover",
  "started_at": $(json_string "${STARTED_AT}"),
  "finished_at": $(json_string "${FINISHED_AT}"),
  "environment": {
    "runtime": "docker",
    "postgres_image": $(json_string "${PG_IMAGE}"),
    "minio_image": $(json_string "${MINIO_IMAGE}"),
    "replication_mode": $(json_string "${SYNC_MODE}")
  },
  "rto_seconds": $(json_number "${RTO_SECONDS}"),
  "rpo_transactions": $(json_number "${LOST_TRANSACTIONS}"),
  "rpo_seconds": $(json_number "${RPO_SECONDS}"),
  "acked_transactions": $(json_number "${ACKED_COUNT}"),
  "recovered_transactions": $(json_number "${RECOVERED_COUNT}"),
  "acked_max_id": $(json_number "${ACKED_MAX_ID}"),
  "recovered_max_id": $(json_number "${RECOVERED_MAX_ID}"),
  "replication_lag_bytes_before_kill": $(json_number "${LAG_BYTES}"),
  "replication_state_before_kill": $(json_string "${REPL_STATE}"),
  "sync_state_before_kill": $(json_string "${SYNC_STATE}"),
  "wal_lsn_before_kill": $(json_string "${WAL_LSN_BEFORE}"),
  "post_promote_write_verified": true,
  "budgets": {"rto_seconds": ${RTO_BUDGET_S}, "rpo_seconds": ${RPO_BUDGET_S}},
  "passed": ${PASSED}
}
EOF
)"

MARKDOWN="$(cat <<EOF
# PostgreSQL streaming failover drill

- Started: ${STARTED_AT}
- Finished: ${FINISHED_AT}
- Postgres image: \`${PG_IMAGE}\`
- Replication mode: **${SYNC_MODE}** (sync_state before kill: \`${SYNC_STATE}\`)
- WAL archive: MinIO \`${MINIO_IMAGE}\` bucket \`${BUCKET}\`

| Metric | Measured | Budget |
|---|---:|---:|
| RTO (SIGKILL -> promoted + writable) | ${RTO_SECONDS}s | ${RTO_BUDGET_S}s |
| RPO (lost committed transactions) | ${LOST_TRANSACTIONS} txns | - |
| RPO (time window of lost txns) | ${RPO_SECONDS}s | ${RPO_BUDGET_S}s |
| Client-acknowledged transactions | ${ACKED_COUNT} | - |
| Replicated transactions after promote | ${RECOVERED_COUNT} | - |
| Last acknowledged id / replicated id | ${ACKED_MAX_ID} / ${RECOVERED_MAX_ID} | - |
| Replication lag before kill | ${LAG_BYTES} bytes | - |

Verification: a new write on the promoted replica (\`id=${NEW_ID}\`) succeeded.

Result: **$( [[ "${PASSED}" == "true" ]] && echo PASS || echo FAIL )**

Reproduce:

\`\`\`bash
scripts/dr/pg_failover_drill.sh --${SYNC_MODE} --writer-seconds ${WRITER_SECONDS}
\`\`\`
EOF
)"

write_report "${REPORT_DIR}" "${REPORT_NAME}" "${JSON}" "${MARKDOWN}"
printf '%s\n' "${MARKDOWN}"
[[ "${PASSED}" == "true" ]] || exit 1