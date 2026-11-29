#!/usr/bin/env bash
# Install Kueue v0.11.1 into a kind cluster and apply the TidalAgent queues.
#
#   deploy/kueue/install.sh [cluster-name]
#
# Network notes (macOS host in this environment):
#   * the release manifest is fetched from github.com (HTTPS);
#   * the controller image is pulled through the DaoCloud registry.k8s.io
#     mirror (k8s.m.daocloud.io) and then loaded directly into the kind nodes,
#     because registry.k8s.io is not reliably reachable from the node network.
#
# The upstream manifest uses imagePullPolicy: Always; it is rewritten to
# IfNotPresent so the kind-loaded image is used instead of a registry pull.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd)
CLUSTER_NAME=${1:-${CLUSTER_NAME:-tidal-scale}}
KUEUE_VERSION=${KUEUE_VERSION:-v0.11.1}
KUEUE_IMAGE=${KUEUE_IMAGE:-registry.k8s.io/kueue/kueue:${KUEUE_VERSION}}
KUEUE_IMAGE_MIRROR=${KUEUE_IMAGE_MIRROR:-k8s.m.daocloud.io/kueue/kueue}
CACHE_DIR=${KUEUE_CACHE_DIR:-/tmp/tidal-kueue}
MANIFEST="$CACHE_DIR/manifests-${KUEUE_VERSION}.yaml"
KUBECTL=${KUBECTL:-kubectl}
CONTEXT="kind-${CLUSTER_NAME}"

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
mkdir -p "$CACHE_DIR"
IMAGE_TAR=$(mktemp "${TMPDIR:-/tmp}/tidal-kueue-image.XXXXXX")
PATCHED=$(mktemp "${TMPDIR:-/tmp}/tidal-kueue-manifest.XXXXXX")
trap 'rm -f "$PATCHED" "$IMAGE_TAR"' EXIT

if [[ ! -s "$MANIFEST" ]]; then
  echo "[kueue] downloading ${KUEUE_VERSION} manifest"
  curl -fsSL --retry 3 --max-time 120 \
    -o "$MANIFEST.tmp" \
    "https://github.com/kubernetes-sigs/kueue/releases/download/${KUEUE_VERSION}/manifests.yaml"
  mv "$MANIFEST.tmp" "$MANIFEST"
fi

if ! docker image inspect "$KUEUE_IMAGE" >/dev/null 2>&1; then
  echo "[kueue] pulling ${KUEUE_IMAGE_MIRROR}:${KUEUE_VERSION} via DaoCloud mirror"
  docker pull "${KUEUE_IMAGE_MIRROR}:${KUEUE_VERSION}"
  docker tag "${KUEUE_IMAGE_MIRROR}:${KUEUE_VERSION}" "$KUEUE_IMAGE"
fi

# `kind load docker-image` uses `ctr images import --all-platforms`, which fails
# for this multi-arch mirror image ("content digest ... not found").  Streaming
# the docker-saved archive into each node's containerd without --all-platforms
# works and keeps the pinned registry.k8s.io tag resolvable.
docker save "$KUEUE_IMAGE" -o "$IMAGE_TAR"
while IFS= read -r node_name; do
  # docker save records the pinned KUEUE_IMAGE tag, which is what the
  # upstream manifest references; no extra retag is needed.
  docker exec -i "$node_name" ctr --namespace=k8s.io images import - <"$IMAGE_TAR" >/dev/null
done < <("$KIND_BIN" get nodes --name "$CLUSTER_NAME")

sed 's/imagePullPolicy: Always/imagePullPolicy: IfNotPresent/g' "$MANIFEST" >"$PATCHED"
# The workloads CRD exceeds the 256 KiB last-applied-configuration annotation
# limit, so use server-side apply (the upstream recommended install mode).
"$KUBECTL" --context "$CONTEXT" apply --server-side --force-conflicts -f "$PATCHED"

"$KUBECTL" --context "$CONTEXT" -n kueue-system rollout status \
  deployment/kueue-controller-manager --timeout=300s

# The CQ/LQ webhooks may need a few seconds after the manager becomes ready.
for attempt in $(seq 1 30); do
  if "$KUBECTL" --context "$CONTEXT" apply -f "$SCRIPT_DIR/queues.yaml" >/dev/null 2>&1; then
    break
  fi
  if [[ "$attempt" -eq 30 ]]; then
    echo "[kueue] failed to apply queues.yaml" >&2
    "$KUBECTL" --context "$CONTEXT" apply -f "$SCRIPT_DIR/queues.yaml"
    exit 1
  fi
  sleep 2
done

"$KUBECTL" --context "$CONTEXT" -n kueue-system get pods
"$KUBECTL" --context "$CONTEXT" get clusterqueues
"$KUBECTL" --context "$CONTEXT" get localqueues -A