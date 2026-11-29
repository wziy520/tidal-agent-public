# Control-plane service images (one target per service).
#
# Build context is the repository root so the same workflow bundle the runner
# and sandbox execute is packaged into the API server image (Spec 13 §7):
#   docker build -f deploy/docker/Dockerfile --target apiserver \
#     -t harbor.example.internal/tidal/apiserver:0.1.0 .
#
# Every target runs ``python -m services.<name>.main``; the Helm chart does not
# need to override ``command`` for these images.

FROM python:3.13-slim AS base
ARG PIP_INDEX_URL=""
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

# python:3.13-slim already ships ca-certificates; no apt packages are needed.
# uvicorn and the service loops handle SIGTERM themselves, so no tini.
WORKDIR /app
COPY platform/pyproject.toml platform/alembic.ini /app/
COPY platform/tidal /app/tidal
COPY platform/services /app/services
COPY platform/alembic /app/alembic
# P0 (iteration 7): the 150 WorkflowDefs are part of the control-plane image;
# without this ``POST /tasks`` with a workflow_id returns 404 after deployment.
COPY agent-runtime/workflows /app/workflows
# The runner also needs the runtime package for workflow routing + gVisor trust
# classification (``services.runner.workflow_host`` imports tidal_runtime).
COPY agent-runtime/pyproject.toml /tmp/agent-runtime/pyproject.toml
COPY agent-runtime/tidal_runtime /tmp/agent-runtime/tidal_runtime
COPY agent-runtime/domain_handlers /tmp/agent-runtime/domain_handlers
COPY agent-runtime/workflows /tmp/agent-runtime/workflows
RUN --mount=type=cache,target=/root/.cache/pip \
    PIP_INDEX_URL="${PIP_INDEX_URL}" pip install . \
 && pip install --no-deps /tmp/agent-runtime \
 && rm -rf /tmp/agent-runtime
# Fail the image build when the bundle is empty or unreadable.
RUN python -c "import pathlib; root = pathlib.Path('/app/workflows'); \
assert len(list(root.rglob('*.yaml'))) >= 149, root"

RUN groupadd --gid 10000 tidal \
 && useradd --uid 10000 --gid tidal --no-create-home \
            --shell /usr/sbin/nologin tidal
USER 10000:10000
ENTRYPOINT ["python", "-m"]

FROM base AS apiserver
EXPOSE 8000
CMD ["services.apiserver.main"]

FROM base AS scheduler
EXPOSE 8001
CMD ["services.scheduler.main"]

FROM base AS runner
EXPOSE 8002
CMD ["services.runner.main"]

FROM base AS watchdog
EXPOSE 8003
CMD ["services.watchdog.main"]

FROM base AS model-gateway
EXPOSE 8004
CMD ["services.modelgateway.main"]

FROM base AS mcp-gateway
EXPOSE 8005
CMD ["services.mcpgateway.main"]

FROM base AS policy
EXPOSE 8007
CMD ["services.policy.main"]

FROM base AS egress-gateway
EXPOSE 8006
CMD ["services.egressgateway.main"]

FROM base AS admission-webhook
EXPOSE 8443
CMD ["services.admissionwebhook.main"]

FROM base AS notifier
CMD ["services.notifier.main"]

FROM base AS distributor
CMD ["services.distributor.main"]