#!/usr/bin/env bash
# Shared helpers for real PostgreSQL failover / PITR drills.
#
# The drills run PostgreSQL 16 primary + streaming replica in Docker and
# archive WAL segments to a real MinIO server.  Everything is disposable and
# namespaced by a prefix so a drill can run beside the development cluster.
#
# Registry access in this environment only works through the DaoCloud mirror
# for library/* images; the MinIO community images are not served by any
# reachable mirror, so the official MinIO release binaries are fetched from
# GitHub releases and baked into a small local image (see ensure_minio_image).

set -euo pipefail

PG_IMAGE="${TIDAL_DR_PG_IMAGE:-postgres:16-alpine}"
PG_IMAGE_MIRROR="${TIDAL_DR_PG_IMAGE_MIRROR:-docker.m.daocloud.io/library/postgres:16-alpine}"
ALPINE_IMAGE="${TIDAL_DR_ALPINE_IMAGE:-alpine:3.20}"
ALPINE_IMAGE_MIRROR="${TIDAL_DR_ALPINE_IMAGE_MIRROR:-docker.m.daocloud.io/library/alpine:3.20}"

MINIO_IMAGE="${TIDAL_DR_MINIO_IMAGE:-tidal/minio:RELEASE.2025-09-07T16-13-09Z}"
MINIO_VERSION="RELEASE.2025-09-07T16-13-09Z"
MC_VERSION="RELEASE.2025-08-13T08-35-41Z"
MINIO_BASE_URL="https://github.com/minio/minio/releases/download/${MINIO_VERSION}"
MC_BASE_URL="https://github.com/minio/mc/releases/download/${MC_VERSION}"
MINIO_BIN_URL="${MINIO_BASE_URL}/minio.linux-amd64.${MINIO_VERSION}"
MINIO_SHA_URL="${MINIO_BIN_URL}.sha256sum"
MC_BIN_URL="${MC_BASE_URL}/mc.linux-amd64.${MC_VERSION}"
MC_SHA_URL="${MC_BIN_URL}.sha256sum"

DR_CACHE_DIR="${TIDAL_DR_CACHE_DIR:-${TMPDIR:-/tmp}/tidal-dr-cache}"
PG_USER="${TIDAL_DR_PG_USER:-postgres}"
PG_PASSWORD="${TIDAL_DR_PG_PASSWORD:-tidal-drill-password}"
PG_DB="${TIDAL_DR_PG_DB:-tidal}"
REPL_USER="${TIDAL_DR_REPL_USER:-replicator}"
REPL_PASSWORD="${TIDAL_DR_REPL_PASSWORD:-replicator-drill-password}"
MINIO_USER="${TIDAL_DR_MINIO_USER:-tidal-drill}"
MINIO_PASSWORD="${TIDAL_DR_MINIO_PASSWORD:-tidal-drill-secret}"

log() { printf '[dr] %s\n' "$*" >&2; }
die() { printf '[dr] ERROR: %s\n' "$*" >&2; exit 1; }

now() { python3 -c 'import time; print(f"{time.time():.6f}")'; }

require_cmd() {
    command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

ensure_image() {
    local local_ref="$1" mirror_ref="$2"
    if docker image inspect "${local_ref}" >/dev/null 2>&1; then
        return 0
    fi
    log "pulling ${mirror_ref}"
    docker pull "${mirror_ref}" >/dev/null
    docker tag "${mirror_ref}" "${local_ref}"
}

ensure_base_images() {
    ensure_image "${PG_IMAGE}" "${PG_IMAGE_MIRROR}"
    ensure_image "${ALPINE_IMAGE}" "${ALPINE_IMAGE_MIRROR}"
}

fetch_checked_binary() {
    local name="$1" url="$2" sha_url="$3"
    local target="${DR_CACHE_DIR}/${name}"
    if [[ -x "${target}" ]]; then
        return 0
    fi
    mkdir -p "${DR_CACHE_DIR}"
    log "downloading ${name} (${url})"
    curl -fSL --retry 5 --retry-delay 2 --max-time 900 -o "${target}.partial" "${url}"
    local expected actual
    expected="$(curl -fsSL --retry 5 --max-time 60 "${sha_url}" | awk 'NR==1 {print $1}')"
    actual="$(shasum -a 256 "${target}.partial" | awk '{print $1}')"
    [[ -n "${expected}" ]] || die "empty checksum for ${name}"
    [[ "${expected}" == "${actual}" ]] || die "checksum mismatch for ${name}: ${expected} != ${actual}"
    mv "${target}.partial" "${target}"
    chmod 0755 "${target}"
    log "${name} sha256=${actual}"
}

ensure_minio_image() {
    if docker image inspect "${MINIO_IMAGE}" >/dev/null 2>&1; then
        return 0
    fi
    fetch_checked_binary "minio" "${MINIO_BIN_URL}" "${MINIO_SHA_URL}"
    fetch_checked_binary "mc" "${MC_BIN_URL}" "${MC_SHA_URL}"
    local build_dir="${DR_CACHE_DIR}/minio-image"
    mkdir -p "${build_dir}"
    cp "${DR_CACHE_DIR}/minio" "${build_dir}/minio"
    cp "${DR_CACHE_DIR}/mc" "${build_dir}/mc"
    cat > "${build_dir}/Dockerfile" <<'EOF'
FROM alpine:3.20
RUN apk add --no-cache ca-certificates
COPY minio /usr/local/bin/minio
COPY mc /usr/local/bin/mc
RUN chmod 0755 /usr/local/bin/minio /usr/local/bin/mc
EXPOSE 9000 9001
ENTRYPOINT ["/usr/local/bin/minio"]
EOF
    log "building ${MINIO_IMAGE} from official MinIO binaries"
    docker build -t "${MINIO_IMAGE}" "${build_dir}" >/dev/null
    docker run --rm --entrypoint /usr/local/bin/minio "${MINIO_IMAGE}" --version >/dev/null
    docker run --rm --entrypoint /usr/local/bin/mc "${MINIO_IMAGE}" --version >/dev/null
}

network_ensure() {
    local network="$1"
    if ! docker network inspect "${network}" >/dev/null 2>&1; then
        docker network create "${network}" >/dev/null
    fi
}

remove_containers_with_prefix() {
    local prefix="$1"
    local ids
    ids="$(docker ps -aq --filter "name=^/${prefix}" 2>/dev/null || true)"
    if [[ -n "${ids}" ]]; then
        # shellcheck disable=SC2086
        docker rm -f ${ids} >/dev/null 2>&1 || true
    fi
}

remove_volumes_with_prefix() {
    local prefix="$1"
    local ids
    ids="$(docker volume ls -q --filter "name=^${prefix}" 2>/dev/null || true)"
    if [[ -n "${ids}" ]]; then
        # shellcheck disable=SC2086
        docker volume rm ${ids} >/dev/null 2>&1 || true
    fi
}

reset_prefix() {
    local prefix="$1"
    remove_containers_with_prefix "${prefix}"
    remove_volumes_with_prefix "${prefix}"
}

cleanup_prefix() {
    local prefix="$1" keep="$2"
    if [[ "${keep}" == "1" ]]; then
        log "keeping containers/volumes with prefix ${prefix}"
        return 0
    fi
    remove_containers_with_prefix "${prefix}"
    remove_volumes_with_prefix "${prefix}"
}

wait_for() {
    local timeout_s="$1" description="$2"
    shift 2
    local deadline
    deadline="$(python3 -c "import time; print(time.time() + ${timeout_s})")"
    while true; do
        if "$@" >/dev/null 2>&1; then
            return 0
        fi
        if python3 -c "import time,sys; sys.exit(0 if time.time() > ${deadline} else 1)"; then
            die "timed out waiting for ${description}"
        fi
        sleep 0.5
    done
}

psql_q() {
    local container="$1" sql="$2"
    docker exec -e PGPASSWORD="${PG_PASSWORD}" "${container}" \
        psql -h 127.0.0.1 -qAt -v ON_ERROR_STOP=1 -U "${PG_USER}" -d "${PG_DB}" -c "${sql}"
}

wait_for_sql() {
    local container="$1" sql="$2" expected="$3" timeout_s="$4"
    local deadline actual
    deadline="$(python3 -c "import time; print(time.time() + ${timeout_s})")"
    while true; do
        actual="$(psql_q "${container}" "${sql}" 2>/dev/null || true)"
        if [[ "${actual}" == "${expected}" ]]; then
            return 0
        fi
        if python3 -c "import time,sys; sys.exit(0 if time.time() > ${deadline} else 1)"; then
            die "timed out waiting for SQL on ${container}: ${sql} (last=${actual})"
        fi
        sleep 0.5
    done
}

start_minio() {
    local name="$1" network="$2" bucket="$3"
    docker volume create "${name}-data" >/dev/null
    docker run -d --name "${name}" --network "${network}" \
        -e "MINIO_ROOT_USER=${MINIO_USER}" \
        -e "MINIO_ROOT_PASSWORD=${MINIO_PASSWORD}" \
        -v "${name}-data:/data" \
        "${MINIO_IMAGE}" server /data --console-address ":9001" >/dev/null
    wait_for 60 "MinIO ${name} health" minio_ready "${name}"
    minio_mc "${name}" mb -p "local/${bucket}" >/dev/null 2>&1 || true
}

minio_ready() {
    local name="$1"
    docker exec "${name}" mc alias set local "http://127.0.0.1:9000" \
        "${MINIO_USER}" "${MINIO_PASSWORD}" >/dev/null 2>&1 \
        && docker exec "${name}" mc ready local >/dev/null 2>&1
}

minio_mc() {
    local name="$1"
    shift
    docker exec "${name}" mc alias set local "http://127.0.0.1:9000" \
        "${MINIO_USER}" "${MINIO_PASSWORD}" >/dev/null
    docker exec "${name}" mc "$@"
}

start_wal_shipper() {
    local name="$1" network="$2" minio="$3" bucket="$4" stage_volume="$5"
    docker run -d --name "${name}" --network "${network}" \
        -v "${stage_volume}:/stage" \
        --entrypoint /bin/sh \
        "${MINIO_IMAGE}" -c "
            mc alias set local 'http://${minio}:9000' '${MINIO_USER}' '${MINIO_PASSWORD}' >/dev/null
            mc mb -p 'local/${bucket}' >/dev/null 2>&1 || true
            while true; do
                mc mirror --overwrite /stage 'local/${bucket}' >/dev/null 2>&1 || true
                sleep 1
            done
        " >/dev/null
}

start_primary() {
    local name="$1" network="$2" stage_volume="$3" sync_mode="$4"
    docker volume create "${name}-data" >/dev/null
    local args=(
        -c wal_level=replica
        -c archive_mode=on
        -c "archive_command=test ! -f /wal-stage/%f && cp %p /wal-stage/%f"
        -c max_wal_senders=10
        -c hot_standby=on
        -c wal_keep_size=256MB
    )
    if [[ "${sync_mode}" == "sync" ]]; then
        # Activate synchronous_standby_names only after the replica streams;
        # otherwise the initial role/table creation blocks on remote_apply.
        args+=(-c synchronous_commit=remote_apply)
    fi
    docker run -d --name "${name}" --network "${network}" \
        -e "POSTGRES_PASSWORD=${PG_PASSWORD}" \
        -e "POSTGRES_DB=${PG_DB}" \
        -v "${name}-data:/var/lib/postgresql/data" \
        -v "${stage_volume}:/wal-stage" \
        --entrypoint /bin/bash \
        "${PG_IMAGE}" -c '
            set -e
            mkdir -p /wal-stage
            chown postgres:postgres /wal-stage
            exec /usr/local/bin/docker-entrypoint.sh postgres "$@"
        ' -- "${args[@]}" >/dev/null
    wait_for 180 "PostgreSQL primary ${name}" \
        docker exec "${name}" pg_isready -h 127.0.0.1 -U "${PG_USER}" -d "${PG_DB}"
    # The official image only writes host entries for normal databases; an
    # explicit replication entry is required for streaming standbys.
    docker exec "${name}" sh -c '
        for u in "$@"; do
            grep -q "^host replication $u " "$PGDATA/pg_hba.conf" || \
                echo "host replication $u 0.0.0.0/0 scram-sha-256" >> "$PGDATA/pg_hba.conf"
        done
    ' -- "${PG_USER}" "${REPL_USER}"
    psql_q "${name}" "SELECT pg_reload_conf()" >/dev/null
}

start_replica() {
    local name="$1" primary="$2" network="$3"
    docker volume create "${name}-data" >/dev/null
    docker run -d --name "${name}" --network "${network}" \
        -e "PGPASSWORD=${REPL_PASSWORD}" \
        -v "${name}-data:/var/lib/postgresql/data" \
        --entrypoint /bin/bash \
        "${PG_IMAGE}" -c "
            set -e
            chown -R postgres:postgres /var/lib/postgresql/data
            chmod 0700 /var/lib/postgresql/data
            rm -rf /var/lib/postgresql/data/*
            gosu postgres pg_basebackup -h '${primary}' -D /var/lib/postgresql/data \
                -U '${REPL_USER}' -Fp -Xs -P -R
            exec gosu postgres postgres
        " >/dev/null
    wait_for 240 "PostgreSQL replica ${name}" \
        docker exec "${name}" pg_isready -h 127.0.0.1 -U "${PG_USER}" -d "${PG_DB}"
    wait_for_sql "${name}" "SELECT pg_is_in_recovery()" "t" 240
}

wait_for_streaming() {
    local primary="$1" timeout_s="${2:-120}"
    local deadline state
    deadline="$(python3 -c "import time; print(time.time() + ${timeout_s})")"
    while true; do
        state="$(psql_q "${primary}" "SELECT COALESCE(state, '') FROM pg_stat_replication LIMIT 1" 2>/dev/null || true)"
        if [[ "${state}" == "streaming" ]]; then
            return 0
        fi
        if python3 -c "import time,sys; sys.exit(0 if time.time() > ${deadline} else 1)"; then
            die "timed out waiting for streaming replication (last state=${state})"
        fi
        sleep 0.5
    done
}

write_report() {
    local report_dir="$1" name="$2" json="$3" markdown="$4"
    mkdir -p "${report_dir}"
    printf '%s\n' "${json}" > "${report_dir}/${name}.json"
    printf '%s\n' "${markdown}" > "${report_dir}/${name}.md"
    log "report written: ${report_dir}/${name}.json / ${report_dir}/${name}.md"
}

json_number() {
    # Normalise a shell numeric value for JSON (empty/invalid -> null).
    python3 - "$1" <<'PY'
import math
import sys

raw = sys.argv[1].strip()
try:
    value = float(raw)
except ValueError:
    print("null")
else:
    print("null" if math.isnan(value) or math.isinf(value) else f"{value:.6f}".rstrip("0").rstrip("."))
PY
}

json_string() {
    python3 - "$1" <<'PY'
import json
import sys

print(json.dumps(sys.argv[1], ensure_ascii=False))
PY
}