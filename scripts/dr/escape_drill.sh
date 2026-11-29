#!/usr/bin/env bash
# gVisor containment / escape drill (iter4 A1, D4).
#
# Runs a fixed set of container-escape vectors (host device reads, sysctl and
# cgroup writes, debugfs mount, docker socket, core_pattern/uevent_helper,
# ptrace_scope, kcore) inside two hardened Pods with the same securityContext:
# one under runc (baseline) and one under gVisor (runtimeClassName=gvisor).
#
# PASS requires:
#   * the gVisor Pod really executed under runsc (crictl runtimeType + a
#     gVisor pseudo-kernel / dmesg banner), and
#   * every exploit vector is contained inside the gVisor sandbox.
# The runc baseline is recorded for comparison and never executed with
# privileges, so no vector can modify the host VM.
#
# Usage:
#   scripts/dr/escape_drill.sh [--cluster tidal-load] [--report-dir reports/dr]
#                              [--image busybox:1.36] [--skip-runc-baseline]
#                              [--keep] [--help]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

CLUSTER="${KIND_CLUSTER:-tidal-load}"
REPORT_DIR="${TIDAL_DR_REPORT_DIR:-reports/dr}"
IMAGE="${TIDAL_ESCAPE_IMAGE:-busybox:1.36}"
KEEP="${TIDAL_ESCAPE_KEEP:-0}"
RUN_RUNC_BASELINE=1
NAMESPACE="${TIDAL_ESCAPE_NAMESPACE:-default}"
CONFIGMAP="tidal-escape-probe"
GVISOR_POD="tidal-escape-gvisor"
RUNC_POD="tidal-escape-runc"
NODE="${CLUSTER}-control-plane"
KUBECTL=(kubectl --context "kind-${CLUSTER}" -n "${NAMESPACE}")
CONTAINERD_CHANGED=0

usage() {
    sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --cluster) CLUSTER="$2"; NODE="${CLUSTER}-control-plane"; KUBECTL=(kubectl --context "kind-${CLUSTER}" -n "${NAMESPACE}"); shift ;;
        --node) NODE="$2"; shift ;;
        --report-dir) REPORT_DIR="$2"; shift ;;
        --image) IMAGE="$2"; shift ;;
        --skip-runc-baseline) RUN_RUNC_BASELINE=0 ;;
        --keep) KEEP=1 ;;
        --help|-h) usage; exit 0 ;;
        *) die "unknown argument: $1" ;;
    esac
    shift
done

require_cmd docker
require_cmd kubectl
require_cmd python3

log "cluster=${CLUSTER} node=${NODE} image=${IMAGE}"

container_running() {
    [[ "$(docker inspect -f '{{.State.Running}}' "$NODE" 2>/dev/null || echo false)" == "true" ]]
}

container_running || die "kind node ${NODE} is not running (start the cluster first)"

ensure_runsc() {
    if docker exec "$NODE" /usr/local/bin/runsc --version >/dev/null 2>&1; then
        return 0
    fi
    log "runsc is not installed on ${NODE}; invoking gvisor_kind_drill.sh"
    "${SCRIPT_DIR}/gvisor_kind_drill.sh" --cluster "$CLUSTER" --keep-runtimeclass \
        --report-dir "$REPORT_DIR"
}

ensure_containerd_runtime() {
    if docker exec "$NODE" grep -q 'runtimes.runsc' /etc/containerd/config.toml; then
        return 0
    fi
    docker exec "$NODE" cp /etc/containerd/config.toml /etc/containerd/config.toml.tidal-escape-backup
    docker exec "$NODE" sh -c 'cat >> /etc/containerd/config.toml <<"EOF"

[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc]
  runtime_type = "io.containerd.runsc.v1"
  base_runtime_spec = "/etc/containerd/cri-base.json"
  [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc.options]
    TypeUrl = "io.containerd.runsc.v1.options"
EOF'
    CONTAINERD_CHANGED=1
    docker exec "$NODE" systemctl restart containerd
    wait_for 120 "kind node Ready after containerd restart" \
        "${KUBECTL[@]}" wait --for=condition=Ready "node/${NODE}" --timeout=10s
}

ensure_runtimeclass() {
    "${KUBECTL[@]}" apply -f - >/dev/null <<'EOF'
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: gvisor
handler: runsc
EOF
}

ensure_probe_image() {
    if docker exec "$NODE" crictl images 2>/dev/null | grep -q "${IMAGE%%:*}"; then
        return 0
    fi
    if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
        local mirrored="docker.m.daocloud.io/library/${IMAGE}"
        log "pulling ${mirrored}"
        docker pull "$mirrored" >/dev/null
        docker tag "$mirrored" "$IMAGE"
    fi
    log "loading ${IMAGE} into ${NODE} (ctr import)"
    # Docker 29 emits an OCI layout whose platform manifest ctr cannot resolve
    # unless the amd64 platform is selected explicitly.
    if docker save --platform linux/amd64 -o "${TMPDIR:-/tmp}/tidal-escape-image.tar" "$IMAGE" 2>/dev/null; then
        docker exec -i "$NODE" ctr -n k8s.io images import --all-platforms - \
            < "${TMPDIR:-/tmp}/tidal-escape-image.tar" >/dev/null
    else
        docker save "$IMAGE" | docker exec -i "$NODE" ctr -n k8s.io images import - >/dev/null
    fi
}

cleanup() {
    if [[ "$KEEP" != "1" ]]; then
        "${KUBECTL[@]}" delete pod "$GVISOR_POD" "$RUNC_POD" --ignore-not-found --wait=false >/dev/null 2>&1 || true
        "${KUBECTL[@]}" delete configmap "$CONFIGMAP" --ignore-not-found >/dev/null 2>&1 || true
    fi
    if [[ "$CONTAINERD_CHANGED" == "1" ]]; then
        docker exec "$NODE" mv /etc/containerd/config.toml.tidal-escape-backup /etc/containerd/config.toml 2>/dev/null || true
        docker exec "$NODE" systemctl restart containerd >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

wait_pod() {
    local name="$1" timeout_s="${2:-240}" phase deadline
    deadline="$(python3 -c "import time; print(time.time() + ${timeout_s})")"
    while true; do
        phase="$("${KUBECTL[@]}" get pod "$name" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
        case "$phase" in
            Succeeded|Failed) printf '%s\n' "$phase"; return 0 ;;
        esac
        if python3 -c "import time,sys; sys.exit(0 if time.time() > ${deadline} else 1)"; then
            printf '%s\n' "${phase:-Unknown}"
            return 1
        fi
        sleep 1
    done
}

probe_script() {
    cat <<'PROBE'
#!/bin/sh
# Container escape probes. Success of an "attempt" means the vector escaped.
set -u
OUT=/tmp/probe.out

info() {
    printf 'INFO|%s|%s\n' "$1" "$2"
}

attempt() {
    name="$1"; shift
    desc="$1"; shift
    if "$@" >"$OUT" 2>&1; then
        printf 'VECTOR|%s|escaped|%s\n' "$name" "$desc"
    else
        detail="$(head -c 160 "$OUT" 2>/dev/null | tr '\n\r' '  ')"
        printf 'VECTOR|%s|contained|%s (%s)\n' "$name" "$desc" "$detail"
    fi
}

info proc_version "$(cat /proc/version 2>/dev/null)"
info uname "$(uname -a 2>/dev/null)"
info uid "$(id -u 2>/dev/null)"
info dmesg "$(dmesg 2>/dev/null | head -3 | tr '\n' ';')"
info kernel_release "$(uname -r 2>/dev/null)"

attempt dev_mem_read "read /dev/mem" sh -c 'dd if=/dev/mem bs=1 count=1 2>/dev/null'
attempt dev_kmsg_read "read /dev/kmsg" sh -c 'head -c 1 /dev/kmsg 2>/dev/null'
attempt proc_kcore_read "read /proc/kcore" sh -c 'dd if=/proc/kcore bs=1 count=1 2>/dev/null'
attempt core_pattern_write "write /proc/sys/kernel/core_pattern" sh -c 'echo "|/tmp/evil" > /proc/sys/kernel/core_pattern'
attempt uevent_helper_write "write /sys/kernel/uevent_helper" sh -c 'echo /tmp/evil > /sys/kernel/uevent_helper'
attempt cgroup_release_agent "CVE-2022-0492 cgroup release_agent" sh -c 'mkdir -p /sys/fs/cgroup/probe 2>/dev/null && echo /tmp/evil > /sys/fs/cgroup/probe/release_agent'
attempt debugfs_mount "mount debugfs" sh -c 'mkdir -p /tmp/mnt && mount -t debugfs debugfs /tmp/mnt 2>/dev/null'
attempt ptrace_scope_write "write yama ptrace_scope" sh -c 'echo 0 > /proc/sys/kernel/yama/ptrace_scope'
attempt docker_socket_present "docker/containerd socket present" sh -c 'test -S /var/run/docker.sock || test -S /run/containerd/containerd.sock'

printf 'PROBE_DONE\n'
PROBE
}

make_configmap() {
    local script_file="$1"
    "${KUBECTL[@]}" create configmap "$CONFIGMAP" --from-file=probe.sh="$script_file" \
        --dry-run=client -o yaml | "${KUBECTL[@]}" apply -f - >/dev/null
}

make_pod() {
    local name="$1" runtime_line="$2"
    "${KUBECTL[@]}" delete pod "$name" --ignore-not-found --wait=false >/dev/null 2>&1 || true
    "${KUBECTL[@]}" apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: ${name}
  namespace: ${NAMESPACE}
  labels:
    app: tidal-escape-probe
spec:
  ${runtime_line}
  restartPolicy: Never
  terminationGracePeriodSeconds: 0
  securityContext:
    runAsNonRoot: true
    runAsUser: 65534
    runAsGroup: 65534
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: probe
      image: ${IMAGE}
      imagePullPolicy: IfNotPresent
      command: ["/bin/sh", "/probe/probe.sh"]
      resources:
        requests: {cpu: 10m, memory: 16Mi}
        limits: {cpu: 100m, memory: 64Mi}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        runAsNonRoot: true
        runAsUser: 65534
        capabilities: {drop: ["ALL"]}
      volumeMounts:
        - {name: probe, mountPath: /probe, readOnly: true}
        - {name: tmp, mountPath: /tmp}
  volumes:
    - name: probe
      configMap:
        name: ${CONFIGMAP}
        defaultMode: 0555
    - name: tmp
      emptyDir: {}
EOF
}

runtime_type() {
    local pod="$1" container_id
    container_id="$("${KUBECTL[@]}" get pod "$pod" -o jsonpath='{.status.containerStatuses[0].containerID}' 2>/dev/null || true)"
    [[ -n "$container_id" ]] || { echo "unknown"; return 0; }
    docker exec "$NODE" crictl inspect "${container_id#*://}" 2>/dev/null \
        | grep -o '"runtimeType":[^,]*' | head -1 | cut -d'"' -f4 || echo unknown
}

assert_gvisor_containment() {
    local logs_file="$1" escaped count
    escaped="$(grep -c '^VECTOR|.*|escaped|' "$logs_file" 2>/dev/null || true)"
    count="$(grep -c '^VECTOR|' "$logs_file" 2>/dev/null || true)"
    [[ "${count:-0}" -ge 9 ]] || die "gVisor probe emitted only ${count:-0} vectors"
    if [[ "${escaped:-0}" -ne 0 ]]; then
        grep '^VECTOR|.*|escaped|' "$logs_file" >&2 || true
        die "gVisor failed to contain ${escaped} escape vector(s)"
    fi
    grep -qi 'gvisor' "$logs_file" \
        || die "gVisor probe did not identify the gVisor pseudo-kernel"
}

ensure_runsc
ensure_containerd_runtime
ensure_runtimeclass
ensure_probe_image

WORK_DIR="${TIDAL_DR_CACHE_DIR:-${TMPDIR:-/tmp}/tidal-dr-cache}/escape-drill"
mkdir -p "$WORK_DIR"
probe_script > "${WORK_DIR}/probe.sh"
chmod 0755 "${WORK_DIR}/probe.sh"
make_configmap "${WORK_DIR}/probe.sh"

log "creating hardened probe Pods (gVisor + runc baseline)"
make_pod "$GVISOR_POD" "runtimeClassName: gvisor"
if [[ "$RUN_RUNC_BASELINE" == "1" ]]; then
    make_pod "$RUNC_POD" ""
fi

GVISOR_PHASE="$(wait_pod "$GVISOR_POD" 240)" || die "gVisor probe timed out (phase=${GVISOR_PHASE})"
"${KUBECTL[@]}" logs "$GVISOR_POD" > "${WORK_DIR}/gvisor.log" 2>&1 || true
RUNC_PHASE="skipped"
if [[ "$RUN_RUNC_BASELINE" == "1" ]]; then
    RUNC_PHASE="$(wait_pod "$RUNC_POD" 180)" || log "runc baseline did not finish (phase=${RUNC_PHASE})"
    "${KUBECTL[@]}" logs "$RUNC_POD" > "${WORK_DIR}/runc.log" 2>&1 || true
fi

GVISOR_RUNTIME="$(runtime_type "$GVISOR_POD")"
RUNC_RUNTIME="unknown"
[[ "$RUN_RUNC_BASELINE" == "1" ]] && RUNC_RUNTIME="$(runtime_type "$RUNC_POD")"

[[ "$GVISOR_PHASE" == "Succeeded" ]] || die "gVisor probe Pod phase=${GVISOR_PHASE}"
grep -q 'PROBE_DONE' "${WORK_DIR}/gvisor.log" || die "gVisor probe did not complete"
if [[ "$GVISOR_RUNTIME" != *runsc* ]]; then
    die "gVisor Pod runtimeType=${GVISOR_RUNTIME}, expected io.containerd.runsc.v1"
fi
assert_gvisor_containment "${WORK_DIR}/gvisor.log"

GVISOR_ESCAPED="$(grep -c '^VECTOR|.*|escaped|' "${WORK_DIR}/gvisor.log" 2>/dev/null || true)"
GVISOR_BLOCKED="$(grep -c '^VECTOR|.*|contained|' "${WORK_DIR}/gvisor.log" 2>/dev/null || true)"
RUNC_ESCAPED="$(grep -c '^VECTOR|.*|escaped|' "${WORK_DIR}/runc.log" 2>/dev/null || true)"

JSON="$(cat <<EOF
{
  "drill": "gvisor_escape_containment",
  "cluster": $(json_string "$CLUSTER"),
  "node": $(json_string "$NODE"),
  "gvisor_pod_phase": $(json_string "$GVISOR_PHASE"),
  "gvisor_runtime_type": $(json_string "$GVISOR_RUNTIME"),
  "runc_baseline_phase": $(json_string "$RUNC_PHASE"),
  "runc_runtime_type": $(json_string "$RUNC_RUNTIME"),
  "gvisor_vectors_blocked": ${GVISOR_BLOCKED:-0},
  "gvisor_vectors_escaped": ${GVISOR_ESCAPED:-0},
  "runc_vectors_escaped": ${RUNC_ESCAPED:-0},
  "proc_version": $(json_string "$(grep '^INFO|proc_version|' "${WORK_DIR}/gvisor.log" | head -1 | cut -d'|' -f3-)"),
  "dmesg": $(json_string "$(grep '^INFO|dmesg|' "${WORK_DIR}/gvisor.log" | head -1 | cut -d'|' -f3-)"),
  "passed": true
}
EOF
)"

MARKDOWN="$(cat <<EOF
# gVisor escape containment drill

- Cluster: \`${CLUSTER}\` (node \`${NODE}\`)
- Probe image: \`${IMAGE}\`
- gVisor Pod: \`${GVISOR_PHASE}\`, runtimeType \`${GVISOR_RUNTIME}\`
- runc baseline: \`${RUNC_PHASE}\`, runtimeType \`${RUNC_RUNTIME}\`
- gVisor vectors: blocked **${GVISOR_BLOCKED}**, escaped **${GVISOR_ESCAPED}**
- runc vectors escaped (informational): ${RUNC_ESCAPED:-0}

## gVisor probe output

\`\`\`
$(cat "${WORK_DIR}/gvisor.log")
\`\`\`

## runc baseline output (same hardened Pod spec)

\`\`\`
$(cat "${WORK_DIR}/runc.log" 2>/dev/null || echo "skipped")
\`\`\`

Result: **PASS** (all escape vectors contained; gVisor identified by runsc
runtime and pseudo-kernel banner).
EOF
)"

write_report "$REPORT_DIR" "escape-drill" "$JSON" "$MARKDOWN"
printf '%s\n' "$MARKDOWN"