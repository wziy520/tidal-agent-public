#!/usr/bin/env bash
# Delete the multi-node kind cluster and its kubeconfig context.
set -euo pipefail

CLUSTER_NAME=${CLUSTER_NAME:-tidal-scale}
KIND_BIN=${KIND_BIN:-}
if [[ -z "$KIND_BIN" ]]; then
  if command -v kind >/dev/null 2>&1; then
    KIND_BIN=$(command -v kind)
  else
    KIND_BIN=/tmp/tidal-tools/kind
  fi
fi

"$KIND_BIN" delete cluster --name "$CLUSTER_NAME"
echo "[kind] cluster $CLUSTER_NAME deleted"