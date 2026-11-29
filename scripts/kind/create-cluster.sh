#!/usr/bin/env bash
# Create the 3-node kind cluster used for multi-node + Kueue scale evidence.
#
#   CLUSTER_NAME=tidal-scale scripts/kind/create-cluster.sh
#
# The kind binary is not on PATH in this environment; KIND_BIN (or the cached
# /tmp/tidal-tools/kind v0.25.0) is used.  The node image is pinned to the
# DaoCloud mirror; Kueue is installed from deploy/kueue/install.sh afterwards.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd)
CLUSTER_NAME=${CLUSTER_NAME:-tidal-scale}
KIND_NODE_IMAGE=${KIND_NODE_IMAGE:-docker.m.daocloud.io/kindest/node:v1.31.0}
KUBECTL=${KUBECTL:-kubectl}
LOADGEN_IMAGE=${LOADGEN_IMAGE:-tidal-loadgen:1}

find_kind() {
  if [[ -n "${KIND_BIN:-}" && -x "${KIND_BIN}" ]]; then
    printf '%s\n' "${KIND_BIN}"
    return
  fi
  if command -v kind >/dev/null 2>&1; then
    command -v kind
    return
  fi
  if [[ -x /tmp/tidal-tools/kind ]]; then
    printf '%s\n' /tmp/tidal-tools/kind
    return
  fi
  echo "kind binary not found; set KIND_BIN" >&2
  exit 1
}

KIND_BIN=$(find_kind)
# See scripts/kind/bin/docker: this host's Docker CLI blocks on `docker run`
# after the container has actually started, which makes kind hang forever.
export PATH="$SCRIPT_DIR/bin:$PATH"

if ! docker image inspect "$KIND_NODE_IMAGE" >/dev/null 2>&1; then
  echo "[kind] pulling node image $KIND_NODE_IMAGE"
  docker pull "$KIND_NODE_IMAGE"
fi

CONFIG=$(mktemp "${TMPDIR:-/tmp}/tidal-kind-3node.XXXXXX")
trap 'rm -f "$CONFIG"' EXIT
sed "s|__KIND_NODE_IMAGE__|$KIND_NODE_IMAGE|g" "$SCRIPT_DIR/kind-3node.yaml" >"$CONFIG"

if "$KIND_BIN" get clusters | grep -qx "$CLUSTER_NAME"; then
  echo "[kind] cluster $CLUSTER_NAME already exists; reusing"
else
  echo "[kind] creating 3-node cluster $CLUSTER_NAME"
  "$KIND_BIN" create cluster --name "$CLUSTER_NAME" --config "$CONFIG" --wait 300s
fi

CONTEXT="kind-$CLUSTER_NAME"
"$KUBECTL" --context "$CONTEXT" wait --for=condition=Ready nodes --all --timeout=300s

# Annotate the simulated GPU workers with the CPU headroom that remains
# reserved for inference/system use (2 CPU: 1.5 kubeReserved + 0.5 system).
while IFS= read -r node_name; do
  "$KUBECTL" --context "$CONTEXT" annotate node "$node_name" --overwrite \
    tidal.io/cpu-headroom=2 \
    tidal.io/gpu-model=sim-h800 \
    tidal.io/tide-role=night-batch >/dev/null
done < <("$KUBECTL" --context "$CONTEXT" get nodes -l 'tidal.io/gpu-sim=true' -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')

if ! docker image inspect "$LOADGEN_IMAGE" >/dev/null 2>&1; then
  echo "[kind] building $LOADGEN_IMAGE"
  docker build -t "$LOADGEN_IMAGE" -f "$SCRIPT_DIR/loadgen.Dockerfile" "$SCRIPT_DIR"
fi
"$KIND_BIN" load docker-image "$LOADGEN_IMAGE" --name "$CLUSTER_NAME"

"$REPO_ROOT/deploy/kueue/install.sh" "$CLUSTER_NAME"

echo
echo "[kind] topology:"
"$KUBECTL" --context "$CONTEXT" get nodes -o custom-columns=\
'NAME:.metadata.name,ROLE:.metadata.labels.node-role\.kubernetes\.io/control-plane,CPU:.status.allocatable.cpu,MEMORY:.status.allocatable.memory,PODS:.status.allocatable.pods,POOL:.metadata.labels.tidal\.io/pool'