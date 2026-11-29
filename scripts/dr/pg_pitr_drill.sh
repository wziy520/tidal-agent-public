#!/usr/bin/env bash
# Real PostgreSQL point-in-time recovery (PITR) drill with WAL archived to MinIO.
#
# Flow:
#   1. start PG primary with archive_mode=on, archive WAL to a staging volume
#   2. a sidecar mirrors staged WAL segments into a real MinIO bucket
#   3. take a base backup, write pre-target rows, record a target timestamp,
#      write post-target rows, force WAL switches and wait for MinIO objects
#   4. stop the primary, mirror the MinIO bucket into a local archive volume
#   5. restore the base backup into a fresh container with
#      recovery_target_time=<marker time> and restore_command reading only the
#      MinIO-mirrored archive
#   6. verify the marker is present, post-target rows are absent, and no
#      pre-target rows were lost; measure RTO from restore start to promotion.
#
# Usage:
#   scripts/dr/pg_pitr_drill.sh [--report-dir reports/dr] [--keep]
#                               [--prefix tidal-dr-pitr] [--port 55434]
#
# Exit code 0 means RTO <= 30 min, zero lost pre-target rows and no post-target
# rows (runbook section 10.3).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

PREFIX="${TIDAL_DR_PREFIX:-tidal-dr-pitr}"
NETWORK="${TIDAL_DR_NETWORK:-tidal-dr-net}"
REPORT_DIR="${TIDAL_DR_REPORT_DIR:-reports/dr}"
REPORT_NAME="${TIDAL_DR_REPORT_NAME:-pg-pitr}"
KEEP="${TIDAL_DR_KEEP:-0}"
RESTORE_PORT="${TIDAL_DR_RESTORE_PORT:-55434}"
BUCKET="dr-pitr"
PRE_ROWS=100
POST_ROWS=100
POST_TARGET_DELAY_S=2
RTO_BUDGET_S=1800
RPO_BUDGET_S=300

usage() {
    sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --report-dir) REPORT_DIR="$2"; shift ;;
        --prefix) PREFIX="$2"; shift ;;
        --port) RESTORE_PORT="$2"; shift ;;
        --keep) KEEP=1 ;;
        --help|-h) usage; exit 0 ;;
        *) die "unknown argument: $1" ;;
    esac
    shift
done

PRIMARY="${PREFIX}-primary"
MINIO="${PREFIX}-minio"
SHIPPER="${PREFIX}-shipper"
RESTORE="${PREFIX}-restore"
BASE_VOLUME="${PREFIX}-basebackup"
MIRROR_VOLUME="${PREFIX}-walmirror"
STAGE_VOLUME="${PREFIX}-walstage"
RESTORE_VOLUME="${PREFIX}-restoredata"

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

log "PITR drill prefix=${PREFIX} restore_port=${RESTORE_PORT}"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

start_minio "${MINIO}" "${NETWORK}" "${BUCKET}"
start_primary "${PRIMARY}" "${NETWORK}" "${STAGE_VOLUME}" "async"
start_wal_shipper "${SHIPPER}" "${NETWORK}" "${MINIO}" "${BUCKET}" "${STAGE_VOLUME}"

psql_q "${PRIMARY}" "CREATE TABLE pitr_events (id bigint PRIMARY KEY, phase text NOT NULL, note text, created_at timestamptz NOT NULL DEFAULT clock_timestamp())" >/dev/null

log "taking base backup"
docker volume create "${BASE_VOLUME}" >/dev/null
docker run --rm --network "${NETWORK}" \
    -e "PGPASSWORD=${PG_PASSWORD}" \
    -v "${BASE_VOLUME}:/backup" \
    --entrypoint /bin/bash \
    "${PG_IMAGE}" -c '
        set -e
        chown -R postgres:postgres /backup
        gosu postgres pg_basebackup -h "$1" -U "$2" -D /backup -Fp -Xs -P
    ' -- "${PRIMARY}" "${PG_USER}" >/dev/null
BASE_BACKUP_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

log "writing ${PRE_ROWS} pre-target rows"
psql_q "${PRIMARY}" "INSERT INTO pitr_events(id, phase, note) SELECT g, 'A', 'pre-target' FROM generate_series(1, ${PRE_ROWS}) AS g" >/dev/null

MARKER="$(psql_q "${PRIMARY}" "WITH ts AS (SELECT clock_timestamp() AS t) INSERT INTO pitr_events(id, phase, note, created_at) SELECT 1000, 'marker', 'pitr-target', t FROM ts RETURNING id || chr(32) || created_at::text")"
MARKER_ID="${MARKER%% *}"
MARKER_TS="${MARKER#* }"
[[ -n "${MARKER_TS}" ]] || die "failed to capture marker timestamp"

# The recovery target must be after the marker transaction committed but well
# before the post-target rows.  A separate statement runs after the INSERT
# autocommits, so it is a safe inclusive upper bound.
TARGET_TS="$(psql_q "${PRIMARY}" "SELECT clock_timestamp()::text")"
[[ -n "${TARGET_TS}" ]] || die "failed to capture PITR target timestamp"

log "marker ${MARKER_ID} at ${MARKER_TS}; target ${TARGET_TS}; waiting ${POST_TARGET_DELAY_S}s"
sleep "${POST_TARGET_DELAY_S}"

log "writing ${POST_ROWS} post-target rows"
psql_q "${PRIMARY}" "INSERT INTO pitr_events(id, phase, note) SELECT 2000 + g, 'B', 'post-target' FROM generate_series(1, ${POST_ROWS}) AS g" >/dev/null

WAL_SWITCH_1="$(psql_q "${PRIMARY}" "SELECT pg_walfile_name(pg_switch_wal())")"
sleep 1
WAL_SWITCH_2="$(psql_q "${PRIMARY}" "SELECT pg_walfile_name(pg_switch_wal())")"
log "waiting for WAL ${WAL_SWITCH_1} and ${WAL_SWITCH_2} in MinIO"

minio_has_object() {
    local wal="$1"
    docker exec "${MINIO}" mc stat "local/${BUCKET}/${wal}" >/dev/null 2>&1
}
wait_for 180 "WAL ${WAL_SWITCH_1} archived to MinIO" minio_has_object "${WAL_SWITCH_1}"
wait_for 180 "WAL ${WAL_SWITCH_2} archived to MinIO" minio_has_object "${WAL_SWITCH_2}"

FAILED_WAL="$(psql_q "${PRIMARY}" "SELECT COALESCE(last_failed_wal, 'none') FROM pg_stat_archiver")"
[[ "${FAILED_WAL}" == "none" ]] || die "WAL archiver recorded a failure: ${FAILED_WAL}"
ARCHIVED_COUNT="$(psql_q "${PRIMARY}" "SELECT archived_count FROM pg_stat_archiver")"
LAST_ARCHIVED_WAL="$(psql_q "${PRIMARY}" "SELECT COALESCE(last_archived_wal, 'none') FROM pg_stat_archiver")"
WAL_OBJECTS="$(minio_mc "${MINIO}" ls --json "local/${BUCKET}" | grep -c '"status":"success"' || true)"

T_STOP_PRIMARY="$(now)"
log "stopping primary and mirroring MinIO WAL archive"
docker stop "${PRIMARY}" >/dev/null

docker volume create "${MIRROR_VOLUME}" >/dev/null
docker run --rm --network "${NETWORK}" \
    -v "${MIRROR_VOLUME}:/wal-archive" \
    --entrypoint /bin/sh \
    "${MINIO_IMAGE}" -c "
        mc alias set local 'http://${MINIO}:9000' '${MINIO_USER}' '${MINIO_PASSWORD}' >/dev/null
        mc mirror --overwrite 'local/${BUCKET}' /wal-archive
    " >/dev/null
MIRROR_OBJECTS="$(docker run --rm -v "${MIRROR_VOLUME}:/wal-archive" "${ALPINE_IMAGE}" \
    sh -c 'ls -1 /wal-archive | wc -l | tr -d " "')"
log "MinIO bucket objects=${WAL_OBJECTS}, mirrored files=${MIRROR_OBJECTS}"

docker volume create "${RESTORE_VOLUME}" >/dev/null
log "restoring base backup and configuring recovery_target_time"
docker run --rm -i \
    -v "${BASE_VOLUME}:/backup" \
    -v "${RESTORE_VOLUME}:/data" \
    "${PG_IMAGE}" bash -s <<INIT
set -e
rm -rf /data/*
cp -a /backup/. /data/
cat >> /data/postgresql.auto.conf <<CONF
restore_command = 'cp /wal-archive/%f %p'
recovery_target_time = '${TARGET_TS}'
recovery_target_action = 'promote'
recovery_target_inclusive = on
CONF
touch /data/recovery.signal
chown -R postgres:postgres /data
chmod 0700 /data
INIT

T_RESTORE_START="$(now)"
docker run -d --name "${RESTORE}" --network "${NETWORK}" \
    -p "${RESTORE_PORT}:5432" \
    -v "${RESTORE_VOLUME}:/var/lib/postgresql/data" \
    -v "${MIRROR_VOLUME}:/wal-archive" \
    "${PG_IMAGE}" >/dev/null

wait_for_sql "${RESTORE}" "SELECT pg_is_in_recovery()" "f" 300
T_RESTORE_READY="$(now)"
RTO_SECONDS="$(python3 -c "print(f'{${T_RESTORE_READY} - ${T_RESTORE_START}:.6f}')")"
END_TO_END_RTO_SECONDS="$(python3 -c "print(f'{${T_RESTORE_READY} - ${T_STOP_PRIMARY}:.6f}')")"

RECOVERY_LOG="$(docker logs "${RESTORE}" 2>&1 | grep -E 'starting point-in-time recovery|redo done|database system is ready|recovery stopping' || true)"

A_COUNT="$(psql_q "${RESTORE}" "SELECT count(*) FROM pitr_events WHERE phase = 'A'")"
MARKER_COUNT="$(psql_q "${RESTORE}" "SELECT count(*) FROM pitr_events WHERE phase = 'marker'")"
B_COUNT="$(psql_q "${RESTORE}" "SELECT count(*) FROM pitr_events WHERE phase = 'B'")"
MAX_ID="$(psql_q "${RESTORE}" "SELECT COALESCE(max(id), 0) FROM pitr_events")"
PRE_TARGET_COUNT="$(psql_q "${RESTORE}" "SELECT count(*) FROM pitr_events WHERE created_at <= '${TARGET_TS}'::timestamptz")"
RECOVERED_MAX_TS="$(psql_q "${RESTORE}" "SELECT COALESCE(max(created_at)::text, '') FROM pitr_events")"

EXPECTED_PRE_TARGET=$((PRE_ROWS + 1))
RPO_ROWS="$(python3 -c "print(max(0, ${EXPECTED_PRE_TARGET} - int(${PRE_TARGET_COUNT})))")"
RPO_SECONDS="$(psql_q "${RESTORE}" "SELECT COALESCE(extract(epoch from ('${TARGET_TS}'::timestamptz - max(created_at))), 0)::numeric(12,6) FROM pitr_events")"

PASSED="$(python3 -c "
ok = (
    int(${A_COUNT}) == ${PRE_ROWS}
    and int(${MARKER_COUNT}) == 1
    and int(${B_COUNT}) == 0
    and int(${MAX_ID}) == 1000
    and int(${RPO_ROWS}) == 0
    and float(${RTO_SECONDS}) <= ${RTO_BUDGET_S}
    and float(${RPO_SECONDS}) <= ${RPO_BUDGET_S}
)
print('true' if ok else 'false')
")"
FINISHED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

JSON="$(cat <<EOF
{
  "drill": "pg_pitr_from_minio_wal",
  "started_at": $(json_string "${STARTED_AT}"),
  "finished_at": $(json_string "${FINISHED_AT}"),
  "environment": {
    "runtime": "docker",
    "postgres_image": $(json_string "${PG_IMAGE}"),
    "minio_image": $(json_string "${MINIO_IMAGE}"),
    "base_backup_at": $(json_string "${BASE_BACKUP_AT}")
  },
  "target_timestamp": $(json_string "${TARGET_TS}"),
  "marker_timestamp": $(json_string "${MARKER_TS}"),
  "marker_id": $(json_number "${MARKER_ID}"),
  "rto_seconds": $(json_number "${RTO_SECONDS}"),
  "end_to_end_rto_seconds": $(json_number "${END_TO_END_RTO_SECONDS}"),
  "rpo_rows": $(json_number "${RPO_ROWS}"),
  "rpo_seconds": $(json_number "${RPO_SECONDS}"),
  "pre_target_rows_expected": ${EXPECTED_PRE_TARGET},
  "pre_target_rows_recovered": $(json_number "${PRE_TARGET_COUNT}"),
  "recovered_max_timestamp": $(json_string "${RECOVERED_MAX_TS}"),
  "post_target_rows_recovered": $(json_number "${B_COUNT}"),
  "wal_archived_count": $(json_number "${ARCHIVED_COUNT}"),
  "wal_last_archived": $(json_string "${LAST_ARCHIVED_WAL}"),
  "wal_switch_segments": [$(json_string "${WAL_SWITCH_1}"), $(json_string "${WAL_SWITCH_2}")],
  "minio_bucket_objects": $(json_number "${WAL_OBJECTS}"),
  "mirrored_wal_files": $(json_number "${MIRROR_OBJECTS}"),
  "budgets": {"rto_seconds": ${RTO_BUDGET_S}, "rpo_seconds": ${RPO_BUDGET_S}},
  "passed": ${PASSED}
}
EOF
)"

MARKDOWN="$(cat <<EOF
# PostgreSQL PITR drill (WAL archived to MinIO)

- Started: ${STARTED_AT}
- Finished: ${FINISHED_AT}
- Postgres image: \`${PG_IMAGE}\`
- Object store: \`${MINIO_IMAGE}\` bucket \`${BUCKET}\`
- Base backup: ${BASE_BACKUP_AT}
- Recovery target: \`${TARGET_TS}\` (marker id ${MARKER_ID} at ${MARKER_TS})
- WAL switches: \`${WAL_SWITCH_1}\`, \`${WAL_SWITCH_2}\`
- MinIO WAL objects: ${WAL_OBJECTS}; mirrored files: ${MIRROR_OBJECTS}

| Metric | Measured | Budget |
|---|---:|---:|
| RTO (restore start -> promoted) | ${RTO_SECONDS}s | ${RTO_BUDGET_S}s |
| End-to-end RTO (primary stop -> promoted) | ${END_TO_END_RTO_SECONDS}s | - |
| RPO (lost pre-target rows) | ${RPO_ROWS} rows | 0 |
| RPO (recovery point behind target) | ${RPO_SECONDS}s | ${RPO_BUDGET_S}s |
| Pre-target rows recovered | ${PRE_TARGET_COUNT} / ${EXPECTED_PRE_TARGET} | - |
| Post-target rows recovered (must be 0) | ${B_COUNT} | 0 |
| Marker row present | ${MARKER_COUNT} | 1 |
| Highest recovered id | ${MAX_ID} | 1000 |

Recovery log:

\`\`\`
${RECOVERY_LOG}
\`\`\`

Result: **$( [[ "${PASSED}" == "true" ]] && echo PASS || echo FAIL )**

Reproduce:

\`\`\`bash
scripts/dr/pg_pitr_drill.sh --port ${RESTORE_PORT}
\`\`\`
EOF
)"

write_report "${REPORT_DIR}" "${REPORT_NAME}" "${JSON}" "${MARKDOWN}"
printf '%s\n' "${MARKDOWN}"
[[ "${PASSED}" == "true" ]] || exit 1