"""TidalAgent image admission webhook (Harbor scan + cosign key-mode gate).

The service is a Kubernetes ``ValidatingWebhookConfiguration`` backend: it
receives ``admission.k8s.io/v1`` AdmissionReview requests for workload
objects, extracts every container image, and admits the object only when the
image reference is pinned to a digest, comes from an allowed registry, has a
successful Harbor scan within policy thresholds, and (optionally) carries a
valid cosign key-mode signature.

The module is intentionally independent from the APIs/servers: it is a pure
policy engine plus a small FastAPI transport.  All failure paths are
fail-closed.  It never mutates the admitted object.
"""