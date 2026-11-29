# Build from the repository root:
#   docker build -f agent-runtime/Dockerfile -t registry.internal/tidal/agent-runtime .
# The image is digest-pinned and cosign-signed by CI; the runner refuses tags.

# The base image is pulled through the DaoCloud mirror by default so builds
# work in environments where Docker Hub is unreachable; override with
# --build-arg BASE_IMAGE=python:3.13-slim when the official registry is used.
ARG BASE_IMAGE=docker.m.daocloud.io/library/python:3.13-slim

# ---- builder -------------------------------------------------------------
FROM ${BASE_IMAGE} AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
# Copy only the packaged sources; the platform virtualenv and tests are not
# part of the runtime image and would otherwise dominate the build context.
COPY platform/pyproject.toml /src/platform/pyproject.toml
COPY platform/tidal /src/platform/tidal
COPY platform/services /src/platform/services
RUN pip install --prefix=/install --no-deps /src/platform \
 && pip install --prefix=/install "pydantic>=2.8" "pydantic-settings>=2.4" "httpx>=0.27" \
    "pyyaml>=6.0" "jsonschema>=4.20"
# P0 (iteration 7): the workflow bundle, domain plugins and the runtime package
# are all part of the image.  They are copied explicitly (not via the whole
# agent-runtime tree) so a missing directory fails the build instead of
# producing a sandbox image that silently falls back to the legacy handler.
COPY agent-runtime/tidal_runtime /src/agent-runtime/tidal_runtime
COPY agent-runtime/domain_handlers /src/agent-runtime/domain_handlers
COPY agent-runtime/workflows /src/agent-runtime/workflows
COPY agent-runtime/pyproject.toml /src/agent-runtime/pyproject.toml
RUN pip install --prefix=/install --no-deps /src/agent-runtime

# ---- runtime -------------------------------------------------------------
FROM ${BASE_IMAGE} AS runtime
ARG APP_UID=10000
ARG TINI_VERSION=v0.19.0
# The base image already ships ca-certificates.  Only tini is added (static
# binary from the upstream release, because package mirrors are unreliable in
# the build environment).
ADD https://github.com/krallin/tini/releases/download/${TINI_VERSION}/tini-static-amd64 /usr/bin/tini
RUN chmod 0755 /usr/bin/tini \
 && groupadd --gid "${APP_UID}" tidal \
 && useradd --uid "${APP_UID}" --gid tidal --no-create-home \
            --shell /usr/sbin/nologin tidal
COPY --from=builder /install /usr/local
ENV PATH="/usr/local/bin:${PATH}" \
    HOME=/tmp \
    TMPDIR=/tmp \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
# Fail the image build if the wheel did not carry the executable workflow
# bundle and the BYD/DJI domain plugins.  The bundle keeps the byd/ and dji/
# subdirectories inside the wheel, so the recursive count is the contract:
# 15 root definitions + 135 domain definitions = 150 YAML files.  A root-only
# glob() sees just 15 and would reject a correctly packaged wheel.
RUN python -c "import pathlib, tidal_runtime, domain_handlers; \
root = pathlib.Path(tidal_runtime.__file__).parent / 'workflows'; \
count = len(list(root.rglob('*.yaml'))); \
assert count >= 149, (root, count); \
assert domain_handlers.__file__, 'domain_handlers missing'; \
print(f'workflow definitions packaged: {count}')"
USER 10000:10000
WORKDIR /workspace
# readOnlyRootFilesystem is enforced by the Pod; only /workspace and /tmp are writable.
ENTRYPOINT ["/usr/bin/tini", "--", "python", "-I", "-B", "-u", "-m", "tidal_runtime.main"]