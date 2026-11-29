# Local development image for all six Python services.
# Build context is the repository root (see docker-compose.yml).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY platform/ /app/
# Spec 13 §7: the API server publishes and validates the same 135 definitions
# the runner/sandbox execute.  The compose context is the repository root, so
# bundle them at the deployment mount discovered by default_workflow_root().
COPY agent-runtime/workflows /app/workflows
# Runner-side workflow routing/trust classification imports tidal_runtime.
COPY agent-runtime/pyproject.toml /tmp/agent-runtime/pyproject.toml
COPY agent-runtime/tidal_runtime /tmp/agent-runtime/tidal_runtime
COPY agent-runtime/domain_handlers /tmp/agent-runtime/domain_handlers
COPY agent-runtime/workflows /tmp/agent-runtime/workflows
RUN pip install --no-cache-dir . \
 && pip install --no-cache-dir --no-deps /tmp/agent-runtime \
 && rm -rf /tmp/agent-runtime

ENV PYTHONPATH=/app
EXPOSE 8000 8001 8002 8003 8004 8005
CMD ["python", "-m", "uvicorn", "services.apiserver.main:app", "--host", "0.0.0.0", "--port", "8000"]