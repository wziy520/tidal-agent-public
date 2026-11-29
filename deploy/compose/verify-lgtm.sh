#!/usr/bin/env bash
# Verify the local LGTM stack: metrics (VictoriaMetrics), logs (Loki),
# traces (Tempo), Grafana datasources/dashboards and alert delivery
# (VictoriaMetrics rule -> Alertmanager -> webhook).
#
#   ./deploy/compose/verify-lgtm.sh            # start stack and verify
#   ./deploy/compose/verify-lgtm.sh --cleanup  # also tear it down afterwards
#
# Image overrides (e.g. a local registry mirror):
#   TIDAL_VM_IMAGE=... TIDAL_LOKI_IMAGE=... TIDAL_TEMPO_IMAGE=...
#   TIDAL_GRAFANA_IMAGE=... TIDAL_AM_IMAGE=... TIDAL_PYTHON_IMAGE=...
set -euo pipefail

# Localhost probes must bypass any corporate HTTP(S)_PROXY.
export no_proxy="${no_proxy:-}${no_proxy:+,}127.0.0.1,localhost"
export NO_PROXY="$no_proxy"

COMPOSE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$COMPOSE_DIR"
COMPOSE=(docker compose -f docker-compose.yml --profile observability)
GRAFANA_AUTH="${TIDAL_GRAFANA_ADMIN_USER:-tidal-admin}:${TIDAL_GRAFANA_ADMIN_PASSWORD:-tidal-dev-admin}"

cleanup() {
  if [[ "${1:-}" == "--cleanup" ]]; then
    echo "[lgtm] stopping observability containers (data volumes kept)"
    "${COMPOSE[@]}" rm -sf victoriametrics vmalert loki tempo alertmanager alert-webhook grafana >/dev/null 2>&1 || true
  fi
}
trap 'cleanup "${1:-}"' EXIT

wait_http() {
  local url="$1" name="$2" timeout="${3:-120}" i=0
  until curl -fsS "$url" >/dev/null 2>&1; do
    i=$((i + 1))
    if (( i > timeout )); then
      echo "[lgtm] ERROR: $name not ready after ${timeout}s ($url)" >&2
      "${COMPOSE[@]}" ps >&2 || true
      "${COMPOSE[@]}" logs --tail=40 "$name" >&2 || true
      exit 1
    fi
    sleep 1
  done
  echo "[lgtm] $name ready"
}

echo "[lgtm] starting observability profile"
"${COMPOSE[@]}" up -d victoriametrics vmalert loki tempo alertmanager alert-webhook grafana

wait_http http://127.0.0.1:8428/health victoriametrics
wait_http http://127.0.0.1:8880/health vmalert
wait_http http://127.0.0.1:3100/ready loki
wait_http http://127.0.0.1:3200/ready tempo
wait_http http://127.0.0.1:9093/-/healthy alertmanager
wait_http http://127.0.0.1:18080/health alert-webhook
wait_http http://127.0.0.1:33000/api/health grafana

echo "[lgtm] metrics: import + query VictoriaMetrics"
SAMPLE_MS="$(python3 -c 'import time; print(int(time.time() * 1000))')"
curl -fsS -X POST --data-binary "tidal_lgtm_smoke{job=\"verify\"} 1 ${SAMPLE_MS}" \
  http://127.0.0.1:8428/api/v1/import/prometheus >/dev/null
METRIC=""
for _ in $(seq 1 20); do
  METRIC="$(curl -fsS -G http://127.0.0.1:8428/api/v1/query \
    --data-urlencode 'query=tidal_lgtm_smoke{job="verify"}')"
  grep -q '"1"' <<<"$METRIC" && break
  sleep 0.5
done
grep -q '"1"' <<<"$METRIC" || {
  echo "[lgtm] ERROR: metric not found: $METRIC" >&2
  exit 1
}
echo "[lgtm] metric visible via PromQL-compatible API"

echo "[lgtm] logs: push + query Loki"
TS_NS="$(python3 -c 'import time; print(time.time_ns())')"
curl -fsS -X POST -H 'Content-Type: application/json' \
  http://127.0.0.1:3100/loki/api/v1/push \
  --data-binary "{\"streams\":[{\"stream\":{\"job\":\"tidal-lgtm-smoke\",\"app\":\"verify\"},\"values\":[[\"${TS_NS}\",\"lgtm smoke marker\"]]}]}" >/dev/null
START_NS="$(python3 -c 'import time; print((int(time.time()) - 300) * 10**9)')"
LOGS="$(curl -fsS -G http://127.0.0.1:3100/loki/api/v1/query_range \
  --data-urlencode 'query={job="tidal-lgtm-smoke"}' \
  --data-urlencode "start=${START_NS}" --data-urlencode 'limit=10')"
grep -q 'lgtm smoke marker' <<<"$LOGS" || {
  echo "[lgtm] ERROR: log not found: $LOGS" >&2
  exit 1
}
echo "[lgtm] log visible via LogQL API"

echo "[lgtm] traces: push OTLP/HTTP + query Tempo"
TRACE_ID="$(python3 - <<'PY'
import json
import time
import urllib.request
import uuid

trace_id = uuid.uuid4().hex
span_id = uuid.uuid4().hex[:16]
now = time.time_ns()
payload = {
    "resourceSpans": [
        {
            "resource": {
                "attributes": [
                    {"key": "service.name", "value": {"stringValue": "tidal-lgtm-smoke"}}
                ]
            },
            "scopeSpans": [
                {
                    "spans": [
                        {
                            "traceId": trace_id,
                            "spanId": span_id,
                            "name": "lgtm-smoke",
                            "kind": 1,
                            "startTimeUnixNano": str(now - 1_000_000),
                            "endTimeUnixNano": str(now),
                        }
                    ]
                }
            ],
        }
    ]
}
request = urllib.request.Request(
    "http://127.0.0.1:4318/v1/traces",
    data=json.dumps(payload).encode(),
    headers={"Content-Type": "application/json"},
)
with urllib.request.urlopen(request, timeout=15) as response:
    if response.status != 200:
        raise SystemExit(f"OTLP push failed: {response.status}")
print(trace_id)
PY
)"
TRACE=""
for _ in $(seq 1 20); do
  TRACE="$(curl -fsS "http://127.0.0.1:3200/api/traces/${TRACE_ID}" 2>/dev/null || true)"
  # Tempo's JSON API encodes traceId in base64; match the span name instead.
  grep -q 'lgtm-smoke' <<<"$TRACE" && break
  sleep 0.5
done
grep -q 'lgtm-smoke' <<<"$TRACE" || {
  echo "[lgtm] ERROR: trace not found: ${TRACE_ID}" >&2
  exit 1
}
echo "[lgtm] trace ${TRACE_ID} visible via Tempo API"

echo "[lgtm] grafana: datasources + dashboards"
DATASOURCES="$(curl -fsS -u "$GRAFANA_AUTH" http://127.0.0.1:33000/api/datasources)"
python3 - "$DATASOURCES" <<'PY'
import json
import sys

datasources = json.loads(sys.argv[1])
uids = {item["uid"] for item in datasources}
expected = {"prometheus", "loki", "tempo"}
missing = expected - uids
if missing:
    raise SystemExit(f"missing grafana datasources: {sorted(missing)}")
print(f"[lgtm] datasources provisioned: {sorted(expected)}")
PY
for uid in prometheus loki; do
  HEALTH="$(curl -fsS -u "$GRAFANA_AUTH" "http://127.0.0.1:33000/api/datasources/uid/${uid}/health")"
  python3 - "$uid" "$HEALTH" <<'PY'
import json
import sys

uid, raw = sys.argv[1], sys.argv[2]
document = json.loads(raw)
if document.get("status") != "OK":
    raise SystemExit(f"grafana datasource {uid} unhealthy: {document}")
print(f"[lgtm] grafana datasource {uid} healthy")
PY
done
# Tempo's datasource plugin has no /health backend route; prove connectivity
# through the Grafana datasource proxy (Tempo /api/echo).
curl -fsS -u "$GRAFANA_AUTH" \
  http://127.0.0.1:33000/api/datasources/proxy/uid/tempo/api/echo >/dev/null
echo "[lgtm] grafana datasource tempo healthy"
SEARCH="$(curl -fsS -u "$GRAFANA_AUTH" 'http://127.0.0.1:33000/api/search?query=TidalAgent')"
python3 - "$SEARCH" <<'PY'
import json
import sys

dashboards = json.loads(sys.argv[1])
if len(dashboards) < 6:
    raise SystemExit(f"expected >=6 dashboards, got {len(dashboards)}")
print(f"[lgtm] dashboards loaded: {len(dashboards)}")
PY

echo "[lgtm] alerts: vmalert rule -> Alertmanager -> webhook"
WEBHOOK_OK=0
for _ in $(seq 1 60); do
  RECEIVED="$(curl -fsS http://127.0.0.1:18080/received || true)"
  if grep -q 'TidalLgtmSmoke' <<<"$RECEIVED"; then
    WEBHOOK_OK=1
    break
  fi
  sleep 1
done
if [[ "$WEBHOOK_OK" != "1" ]]; then
  echo "[lgtm] ERROR: alert TidalLgtmSmoke not delivered to webhook" >&2
  "${COMPOSE[@]}" logs --tail=40 alertmanager >&2 || true
  "${COMPOSE[@]}" logs --tail=40 victoriametrics >&2 || true
  exit 1
fi
echo "[lgtm] alert delivered to webhook receiver"

echo "[lgtm] PASS: metrics, logs, traces, grafana datasources/dashboards, alert delivery"