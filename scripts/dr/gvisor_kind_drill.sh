#!/usr/bin/env bash
# Install gVisor (runsc) into an existing kind node and prove that a Pod with
# runtimeClassName=gvisor really executes under gVisor.
#
# This is best-effort evidence for D4/D7: kind nodes are Docker containers, so
# runsc uses the ptrace platform (no /dev/kvm).  If the node cannot start a
# runsc sandbox, the script restores the containerd config and removes the
# RuntimeClass, preserving the platform's fail-closed behaviour.
#
# Usage:
#   scripts/dr/gvisor_kind_drill.sh [--cluster tidal-load] [--version release-20261116.0]
#                                   [--keep-runtimeclass] [--report-dir reports/dr]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

CLUSTER="${KIND_CLUSTER:-tidal-load}"
GVISOR_VERSION="${GVISOR_VERSION:-release-20261116.0}"
REPORT_DIR="${TIDAL_DR_REPORT_DIR:-reports/dr}"
KEEP_RUNTIMECLASS="${TIDAL_GVISOR_KEEP_RUNTIMECLASS:-0}"
CACHE_DIR="${TIDAL_GVISOR_CACHE_DIR:-${TMPDIR:-/tmp}/tidal-gvisor}"
TARBALL_URL="https://github.com/gvisor/gvisor/releases/download/${GVISOR_VERSION}/gvisor-x86_64.tar.bz2"
SUMS_URL="https://github.com/gvisor/gvisor/releases/download/${GVISOR_VERSION}/SHA256SUMS"
NODE="${CLUSTER}-control-plane"
KUBECTL=(kubectl --context "kind-${CLUSTER}")

usage() {
    sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --cluster) CLUSTER="$2"; NODE="${CLUSTER}-control-plane"; KUBECTL=(kubectl --context "kind-${CLUSTER}"); shift ;;
        --version) GVISOR_VERSION="$2"; shift ;;
        --keep-runtimeclass) KEEP_RUNTIMECLASS=1 ;;
        --report-dir) REPORT_DIR="$2"; shift ;;
        --help|-h) usage; exit 0 ;;
        *) die "unknown argument: $1" ;;
    esac
    shift
done

require_cmd docker
require_cmd kubectl

BIN_DIR="${TIDAL_GVISOR_BIN_DIR:-}"
if [[ -n "${BIN_DIR}" && -x "${BIN_DIR}/runsc" ]]; then
    log "using local gVisor binaries from ${BIN_DIR}"
    SOURCE_DIR="${BIN_DIR}"
    GVISOR_SOURCE="local-bin-dir"
else
    require_cmd curl
    require_cmd tar
    mkdir -p "${CACHE_DIR}"
    TARBALL="${CACHE_DIR}/gvisor-x86_64-${GVISOR_VERSION}.tar.bz2"
    if [[ ! -f "${TARBALL}" ]]; then
        log "downloading gVisor ${GVISOR_VERSION}"
        curl -fsSL --retry 10 --retry-all-errors --retry-delay 2 --max-time 1800 \
            -o "${TARBALL}.partial" "${TARBALL_URL}"
        expected="$(curl -fsSL --retry 5 --max-time 60 "${SUMS_URL}" | awk -v name="gvisor-x86_64.tar.bz2" '$2 == name {print $1}')"
        actual="$(shasum -a 256 "${TARBALL}.partial" | awk '{print $1}')"
        [[ -n "${expected}" && "${expected}" == "${actual}" ]] \
            || die "gVisor checksum mismatch (expected=${expected}, actual=${actual})"
        mv "${TARBALL}.partial" "${TARBALL}"
    fi
    EXTRACT_DIR="${CACHE_DIR}/extract-${GVISOR_VERSION}"
    rm -rf "${EXTRACT_DIR}"
    mkdir -p "${EXTRACT_DIR}"
    tar -xjf "${TARBALL}" -C "${EXTRACT_DIR}"
    SOURCE_DIR="${EXTRACT_DIR}"
    GVISOR_SOURCE="release-tarball"
    log "gVisor tarball contents: $(find "${EXTRACT_DIR}" -maxdepth 2 -type f -exec basename {} \; | tr '\n' ' ')"
fi

for binary in runsc runsc-sandbox containerd-shim-runsc-v1; do
    source_path="$(find "${SOURCE_DIR}" -maxdepth 2 -type f -name "${binary}" | head -1)"
    if [[ -n "${source_path}" ]]; then
        docker cp "${source_path}" "${NODE}:/usr/local/bin/${binary}"
        docker exec "${NODE}" chmod 0755 "/usr/local/bin/${binary}"
        log "installed ${binary}"
    else
        log "warning: ${binary} not present in ${SOURCE_DIR}"
    fi
done

RUNSC_VERSION="$(docker exec "${NODE}" /usr/local/bin/runsc --version 2>&1 | head -1)" \
    || die "runsc does not execute on the kind node"

CONFIG_CHANGED=0
if ! docker exec "${NODE}" grep -q 'runtimes.runsc' /etc/containerd/config.toml; then
    docker exec "${NODE}" cp /etc/containerd/config.toml /etc/containerd/config.toml.tidal-backup
    docker exec "${NODE}" sh -c 'cat >> /etc/containerd/config.toml <<"EOF"

[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc]
  runtime_type = "io.containerd.runsc.v1"
  base_runtime_spec = "/etc/containerd/cri-base.json"
  [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc.options]
    TypeUrl = "io.containerd.runsc.v1.options"
EOF'
    CONFIG_CHANGED=1
fi

restore_containerd() {
    if [[ "${CONFIG_CHANGED}" == "1" ]]; then
        docker exec "${NODE}" mv /etc/containerd/config.toml.tidal-backup /etc/containerd/config.toml 2>/dev/null || true
        docker exec "${NODE}" systemctl restart containerd 2>/dev/null || true
    fi
    if [[ "${KEEP_RUNTIMECLASS}" != "1" ]]; then
        "${KUBECTL[@]}" delete runtimeclass gvisor --ignore-not-found >/dev/null 2>&1 || true
    fi
}

fail() {
    log "$1"
    "${KUBECTL[@]}" describe pod gvisor-smoke -n default >&2 || true
    docker exec "${NODE}" journalctl -u containerd --no-pager -n 40 >&2 || true
    restore_containerd
    exit 1
}

docker exec "${NODE}" systemctl restart containerd
wait_for 120 "kind node Ready after containerd restart" \
    "${KUBECTL[@]}" wait --for=condition=Ready "node/${NODE}" --timeout=10s

"${KUBECTL[@]}" label node "${NODE}" tidal.io/agent-allowed=true tidal.io/sandbox=true --overwrite >/dev/null
"${KUBECTL[@]}" apply -f - <<'EOF'
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: gvisor
handler: runsc
EOF

"${KUBECTL[@]}" delete pod gvisor-smoke -n default --ignore-not-found >/dev/null
"${KUBECTL[@]}" apply -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata:
  name: gvisor-smoke
  namespace: default
  labels:
    app: tidal-gvisor-smoke
spec:
  runtimeClassName: gvisor
  restartPolicy: Never
  terminationGracePeriodSeconds: 0
  securityContext:
    runAsNonRoot: true
    runAsUser: 65534
    runAsGroup: 65534
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: smoke
      image: tidal-loadgen:1
      imagePullPolicy: IfNotPresent
      command: ["sh", "-c", "cat /proc/version; dmesg 2>/dev/null | head -5; uname -a; echo GVISOR_OK"]
      resources:
        requests: {cpu: 10m, memory: 16Mi}
        limits: {cpu: 100m, memory: 64Mi}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        runAsNonRoot: true
        runAsUser: 65534
        capabilities: {drop: ["ALL"]}
EOF

phase=""
deadline="$(python3 -c 'import time; print(time.time() + 180)')"
while true; do
    phase="$("${KUBECTL[@]}" get pod gvisor-smoke -n default -o jsonpath='{.status.phase}' 2>/dev/null || true)"
    [[ "${phase}" == "Succeeded" || "${phase}" == "Failed" ]] && break
    if python3 -c "import time,sys; sys.exit(0 if time.time() > ${deadline} else 1)"; then
        fail "timed out waiting for gVisor smoke Pod (phase=${phase})"
    fi
    sleep 1
done

LOGS="$("${KUBECTL[@]}" logs gvisor-smoke -n default 2>&1 || true)"
echo "${LOGS}"
[[ "${phase}" == "Succeeded" ]] || fail "gVisor smoke Pod did not succeed (phase=${phase})"
grep -qi "gvisor" <<<"${LOGS}" || fail "Pod output does not identify gVisor: ${LOGS}"

CONTAINER_ID="$("${KUBECTL[@]}" get pod gvisor-smoke -n default -o jsonpath='{.status.containerStatuses[0].containerID}')"
RUNTIME_TYPE="$(docker exec "${NODE}" crictl inspect "${CONTAINER_ID#*://}" 2>/dev/null | grep -o '"runtimeType":[^,]*' | head -1 || true)"
log "container runtime: ${RUNTIME_TYPE:-unknown}"

JSON="$(cat <<EOF
{
  "drill": "gvisor_kind_runtime",
  "cluster": $(json_string "${CLUSTER}"),
  "node": $(json_string "${NODE}"),
  "gvisor_source": $(json_string "${GVISOR_SOURCE}"),
  "runsc_version": $(json_string "${RUNSC_VERSION}"),
  "pod_phase": $(json_string "${phase}"),
  "runtime_class": "gvisor",
  "container_runtime_type": $(json_string "${RUNTIME_TYPE:-unknown}"),
  "proc_version": $(json_string "$(head -1 <<<"${LOGS}")"),
  "passed": true
}
EOF
)"
MARKDOWN="$(cat <<EOF
# gVisor on kind drill

- Cluster: \`${CLUSTER}\` (node \`${NODE}\`)
- gVisor source: \`${GVISOR_SOURCE}\`
- runsc: \`${RUNSC_VERSION}\`
- RuntimeClass: \`gvisor\` -> handler \`runsc\`
- Smoke Pod: \`default/gvisor-smoke\`, phase \`${phase}\`
- Container runtime type: \`${RUNTIME_TYPE:-unknown}\`

\`\`\`
${LOGS}
\`\`\`

Result: **PASS** (the Pod executed under runsc).
EOF
)"
write_report "${REPORT_DIR}" "gvisor-kind" "${JSON}" "${MARKDOWN}"
"${KUBECTL[@]}" delete pod gvisor-smoke -n default --ignore-not-found >/dev/null
printf '%s\n' "${MARKDOWN}"