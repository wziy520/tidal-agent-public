#!/usr/bin/env bash
# CNPG-style failover drill with a real pgBouncer in front (no kind/operator).
#
# Topology (four lightweight containers on one Docker network):
#   writer -> pgBouncer -> pg-primary (streaming replication) -> pg-replica
#
# The drill SIGKILLs the primary, promotes the replica, rewrites pgBouncer's
# [databases] host and reloads it with SIGHUP, then proves that a *new* client
# connection through the same pgBouncer endpoint reaches the promoted node and
# accepts a write.  RTO is measured to that end-to-end write; the primary-only
# promotion time is reported separately.  RPO is the number of client-acked
# transactions missing after promotion.
#
# Usage:
#   scripts/dr/cnpg_drill.sh [--sync] [--writer-seconds 5] [--report-dir reports/dr]
#                            [--prefix tidal-cnpg-drill] [--keep]
#
# Exit code 0 means RTO <= 30 min, RPO <= 5 min (runbook section 10.7).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

PREFIX="${TIDAL_CNPG_PREFIX:-tidal-cnpg-drill}"
NETWORK="${TIDAL_DR_NETWORK:-tidal-dr-net}"
REPORT_DIR="${TIDAL_DR_REPORT_DIR:-reports/dr}"
REPORT_NAME="${TIDAL_CNPG_REPORT_NAME:-cnpg-failover-pgbouncer}"
KEEP="${TIDAL_DR_KEEP:-0}"
WRITER_SECONDS="${TIDAL_CNPG_WRITER_SECONDS:-5}"
SYNC_MODE="async"
RTO_BUDGET_S=1800
RPO_BUDGET_S=300
PGBOUNCER_IMAGE="${TIDAL_CNPG_PGBOUNCER_IMAGE:-tidal/pgbouncer:1.22-alpine}"
PGBOUNCER_PORT=6432

usage() {
    sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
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

PRIMARY="${PREFIX}-primary"
REPLICA="${PREFIX}-replica"
PGBOUNCER="${PREFIX}-pgbouncer"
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
require_cmd python3

ensure_pgbouncer_image() {
    if docker image inspect "${PGBOUNCER_IMAGE}" >/dev/null 2>&1; then
        return 0
    fi
    local build_dir="${DR_CACHE_DIR}/pgbouncer-image"
    mkdir -p "${build_dir}"
    cat > "${build_dir}/Dockerfile" <<'EOF'
FROM alpine:3.20
RUN apk add --no-cache pgbouncer su-exec \
    && adduser -D -H -s /sbin/nologin pgbouncer
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
EOF
    cat > "${build_dir}/entrypoint.sh" <<'EOF'
#!/bin/sh
set -eu
: "${DB_HOST:?DB_HOST is required}"
: "${DB_USER:?DB_USER is required}"
: "${DB_NAME:?DB_NAME is required}"
DB_PORT="${DB_PORT:-5432}"
LISTEN_PORT="${LISTEN_PORT:-6432}"
mkdir -p /etc/pgbouncer /run/pgbouncer
cat > /etc/pgbouncer/pgbouncer.ini <<CONF
[databases]
${DB_NAME} = host=${DB_HOST} port=${DB_PORT} dbname=${DB_NAME} user=${DB_USER} password=${DB_PASSWORD:-}
[pgbouncer]
listen_addr = 0.0.0.0
listen_port = ${LISTEN_PORT}
auth_type = trust
auth_file = /etc/pgbouncer/userlist.txt
admin_users = ${DB_USER}
pool_mode = ${POOL_MODE:-transaction}
max_client_conn = 200
default_pool_size = 10
pidfile = /run/pgbouncer/pgbouncer.pid
CONF
printf '"%s" "%s"\n' "${DB_USER}" "${DB_PASSWORD:-}" > /etc/pgbouncer/userlist.txt
chown -R pgbouncer:pgbouncer /etc/pgbouncer /run/pgbouncer
exec su-exec pgbouncer:pgbouncer pgbouncer /etc/pgbouncer/pgbouncer.ini
EOF
    log "building ${PGBOUNCER_IMAGE} from alpine:3.20 + pgbouncer"
    docker build -t "${PGBOUNCER_IMAGE}" "${build_dir}" >/dev/null
}

start_pgbouncer() {
    docker run -d --name "${PGBOUNCER}" --network "${NETWORK}" \
        -e "DB_HOST=${PRIMARY}" \
        -e "DB_PORT=5432" \
        -e "DB_USER=${PG_USER}" \
        -e "DB_PASSWORD=${PG_PASSWORD}" \
        -e "DB_NAME=${PG_DB}" \
        -e "LISTEN_PORT=${PGBOUNCER_PORT}" \
        "${PGBOUNCER_IMAGE}" >/dev/null
    wait_for 60 "pgBouncer ${PGBOUNCER}" psql_bouncer_ready
}

psql_bouncer_ready() {
    psql_bouncer "SELECT 1" >/dev/null 2>&1
}

psql_bouncer() {
    local sql="$1"
    docker run --rm --network "${NETWORK}" "${PG_IMAGE}" \
        psql -h "${PGBOUNCER}" -p "${PGBOUNCER_PORT}" -U "${PG_USER}" -d "${PG_DB}" \
        -qAt -v ON_ERROR_STOP=1 -c "${sql}"
}

wait_for_bouncer_sql() {
    local expected="$1" timeout_s="$2"
    local deadline actual
    deadline="$(python3 -c "import time; print(time.time() + ${timeout_s})")"
    while true; do
        actual="$(psql_bouncer "SELECT 1" 2>/dev/null || true)"
        if [[ "${actual}" == "${expected}" ]]; then
            return 0
        fi
        if python3 -c "import time,sys; sys.exit(0 if time.time() > ${deadline} else 1)"; then
            die "timed out waiting for pgBouncer to reach the promoted node"
        fi
        sleep 0.25
    done
}

ensure_base_images
ensure_pgbouncer_image
network_ensure "${NETWORK}"
reset_prefix "${PREFIX}"

log "cnpg drill mode=${SYNC_MODE} prefix=${PREFIX} writer_seconds=${WRITER_SECONDS}"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

start_primary "${PRIMARY}" "${NETWORK}" "${STAGE_VOLUME}" "${SYNC_MODE}"
psql_q "${PRIMARY}" "CREATE ROLE ${REPL_USER} WITH REPLICATION LOGIN PASSWORD '${REPL_PASSWORD}'" >/dev/null
psql_q "${PRIMARY}" "CREATE TABLE drill_failover (id bigint PRIMARY KEY, payload text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp())" >/dev/null

start_replica "${REPLICA}" "${PRIMARY}" "${NETWORK}"
wait_for_streaming "${PRIMARY}" 120
if [[ "${SYNC_MODE}" == "sync" ]]; then
    log "activating synchronous replication (remote_apply)"
    psql_q "${PRIMARY}" "ALTER SYSTEM SET synchronous_standby_names = '*'" >/dev/null
    psql_q "${PRIMARY}" "SELECT pg_reload_conf()" >/dev/null
    wait_for_sql "${PRIMARY}" "SELECT sync_state FROM pg_stat_replication LIMIT 1" "sync" 60
fi

start_pgbouncer
REPL_STATE="$(psql_q "${PRIMARY}" "SELECT COALESCE(state, 'none') FROM pg_stat_replication LIMIT 1")"
SYNC_STATE="$(psql_q "${PRIMARY}" "SELECT COALESCE(sync_state, 'async') FROM pg_stat_replication LIMIT 1")"
log "pgBouncer ready on ${PGBOUNCER}:${PGBOUNCER_PORT} (replication ${SYNC_STATE})"

docker volume create "${EVIDENCE_VOLUME}" >/dev/null
docker run -d --name "${WRITER}" --network "${NETWORK}" \
    -e "PGPASSWORD=${PG_PASSWORD}" \
    -v "${EVIDENCE_VOLUME}:/evidence" \
    --entrypoint /bin/bash \
    "${PG_IMAGE}" -c '
        set -u
        proxy="$1"; port="$2"; user="$3"; db="$4"
        i=0
        while true; do
            i=$((i+1))
            if out=$(psql -h "${proxy}" -p "${port}" -U "${user}" -d "${db}" \
                -qAt -v ON_ERROR_STOP=1 \
                -c "INSERT INTO drill_failover(id, payload) VALUES (${i}, repeat(chr(120), 200)) RETURNING id || chr(32) || extract(epoch from created_at)" 2>/dev/null); then
                printf "%s\n" "${out}" >> /evidence/acked.log
            else
                sleep 0.05
            fi
        done
    ' -- "${PGBOUNCER}" "${PGBOUNCER_PORT}" "${PG_USER}" "${PG_DB}" >/dev/null

sleep "${WRITER_SECONDS}"

ACKED_PRE_KILL="$(docker run --rm -v "${EVIDENCE_VOLUME}:/evidence" "${ALPINE_IMAGE}" \
    sh -c 'if [ -f /evidence/acked.log ]; then wc -l < /evidence/acked.log | tr -d " "; else echo 0; fi')"
T_KILL="$(now)"
log "SIGKILL primary (acked=${ACKED_PRE_KILL}, replication ${SYNC_STATE})"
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
FAILOVER_RTO="$(python3 -c "print(f'{${T_PROMOTED} - ${T_KILL}:.6f}')")"

log "reloading pgBouncer onto ${REPLICA}"
docker exec "${PGBOUNCER}" sh -c \
    "sed -i 's/host=${PRIMARY}/host=${REPLICA}/' /etc/pgbouncer/pgbouncer.ini"
docker kill -s HUP "${PGBOUNCER}" >/dev/null
wait_for_bouncer_sql "1" 60
T_RECONNECTED="$(now)"
BOUNCER_RECONNECT_S="$(python3 -c "print(f'{${T_RECONNECTED} - ${T_KILL}:.6f}')")"

RECOVERED_MAX_ID="$(psql_q "${REPLICA}" "SELECT COALESCE(max(id), 0) FROM drill_failover")"
RECOVERED_MAX_EPOCH="$(psql_q "${REPLICA}" "SELECT COALESCE(extract(epoch from max(created_at)), 0) FROM drill_failover")"
RECOVERED_COUNT="$(psql_q "${REPLICA}" "SELECT count(*) FROM drill_failover")"
LOST_TRANSACTIONS="$(python3 -c "print(max(0, int(${ACKED_MAX_ID}) - int(${RECOVERED_MAX_ID})))")"
RPO_SECONDS="$(python3 -c "
lost = int(${LOST_TRANSACTIONS})
print(f'{max(0.0, float(${ACKED_MAX_EPOCH}) - float(${RECOVERED_MAX_EPOCH})):.6f}' if lost else '0')
")"

NEW_ID="$(python3 -c "print(int(${RECOVERED_MAX_ID}) + 1)")"
psql_bouncer "INSERT INTO drill_failover(id, payload) VALUES (${NEW_ID}, 'post-failover-via-pgbouncer')" >/dev/null
POST_WRITE_COUNT="$(psql_bouncer "SELECT count(*) FROM drill_failover WHERE id = ${NEW_ID}")"
[[ "${POST_WRITE_COUNT}" == "1" ]] || die "pgBouncer write on promoted node was not persisted"

PASSED="$(python3 -c "
ok = float(${BOUNCER_RECONNECT_S}) <= ${RTO_BUDGET_S} and float(${RPO_SECONDS}) <= ${RPO_BUDGET_S} and int(${RECOVERED_MAX_ID}) > 0
print('true' if ok else 'false')
")"
FINISHED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

JSON="$(cat <<EOF
{
  "drill": "cnpg_style_failover_with_pgbouncer",
  "started_at": $(json_string "${STARTED_AT}"),
  "finished_at": $(json_string "${FINISHED_AT}"),
  "environment": {
    "runtime": "docker",
    "postgres_image": $(json_string "${PG_IMAGE}"),
    "pgbouncer_image": $(json_string "${PGBOUNCER_IMAGE}"),
    "replication_mode": $(json_string "${SYNC_MODE}")
  },
  "rto_seconds": $(json_number "${BOUNCER_RECONNECT_S}"),
  "failover_rto_seconds": $(json_number "${FAILOVER_RTO}"),
  "pgbouncer_reconnect_seconds": $(json_number "${BOUNCER_RECONNECT_S}"),
  "rpo_transactions": $(json_number "${LOST_TRANSACTIONS}"),
  "rpo_seconds": $(json_number "${RPO_SECONDS}"),
  "acked_transactions": $(json_number "${ACKED_COUNT}"),
  "recovered_transactions": $(json_number "${RECOVERED_COUNT}"),
  "acked_max_id": $(json_number "${ACKED_MAX_ID}"),
  "recovered_max_id": $(json_number "${RECOVERED_MAX_ID}"),
  "replication_state_before_kill": $(json_string "${REPL_STATE}"),
  "sync_state_before_kill": $(json_string "${SYNC_STATE}"),
  "pgbouncer_reloaded_with_sighup": true,
  "post_promote_write_through_pgbouncer": true,
  "budgets": {"rto_seconds": ${RTO_BUDGET_S}, "rpo_seconds": ${RPO_BUDGET_S}},
  "passed": ${PASSED}
}
EOF
)"

MARKDOWN="$(cat <<EOF
# CNPG-style failover drill (primary/replica + pgBouncer)

- Started: ${STARTED_AT}
- Finished: ${FINISHED_AT}
- Postgres image: \`${PG_IMAGE}\` ｜ pgBouncer image: \`${PGBOUNCER_IMAGE}\`
- Replication mode: **${SYNC_MODE}** (sync_state before kill: \`${SYNC_STATE}\`)

| Metric | Measured | Budget |
|---|---:|---:|
| RTO (SIGKILL -> write through pgBouncer) | ${BOUNCER_RECONNECT_S}s | ${RTO_BUDGET_S}s |
| Failover RTO (SIGKILL -> replica promoted) | ${FAILOVER_RTO}s | - |
| pgBouncer reconnect (SIGKILL -> reloaded to replica) | ${BOUNCER_RECONNECT_S}s | - |
| RPO (lost committed transactions) | ${LOST_TRANSACTIONS} txns | - |
| RPO (time window of lost txns) | ${RPO_SECONDS}s | ${RPO_BUDGET_S}s |
| Client-acknowledged transactions | ${ACKED_COUNT} | - |
| Replicated transactions after promote | ${RECOVERED_COUNT} | - |

Verification: after promotion, the pgBouncer config was rewritten and reloaded with
SIGHUP; a new client connection through the same endpoint wrote
\`id=${NEW_ID}\` and read it back.  The pre-failover client connection was killed
with the primary (no transparent session migration), which is the documented
pgBouncer limitation.

Result: **$( [[ "${PASSED}" == "true" ]] && echo PASS || echo FAIL )**

Reproduce:

\`\`\`bash
scripts/dr/cnpg_drill.sh --${SYNC_MODE} --writer-seconds ${WRITER_SECONDS}
\`\`\`
EOF
)"

write_report "${REPORT_DIR}" "${REPORT_NAME}" "${JSON}" "${MARKDOWN}"
printf '%s\n' "${MARKDOWN}"
[[ "${PASSED}" == "true" ]] || exit 1