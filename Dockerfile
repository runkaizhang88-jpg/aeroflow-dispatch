# ==========================================================================
# AeroFlow Dispatch v10.0 — China National Unified OCC Multi-Arch Container
# Supports: linux/amd64 (x86_64 / Hygon / Zhaoxin) & linux/arm64 (Kunpeng / Phytium)
# Host OS Compatibility: Kylin V10, UOS V20, openEuler, Ubuntu/Debian Linux
# Stage 1: Native-arch TypeScript check, unit tests & self-contained esbuild bundle
# Stage 2: Air-gap, non-root Python 3.12 runtime (zero runtime CDN/font/pip traffic)
#          Selectable runtime role:
#            - API Gateway (default): CMD ["python3", "run.py"]
#            - Compute Worker pool:   override CMD to ["python3", "-m", "aeroflow.worker"]
# ==========================================================================

FROM --platform=$BUILDPLATFORM node:22-alpine AS frontend-builder
ARG NPM_REGISTRY=""
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN if [ -n "${NPM_REGISTRY}" ]; then npm config set registry "${NPM_REGISTRY}"; fi \
    && npm ci --no-audit --no-fund
COPY frontend/tsconfig.json ./
COPY frontend/src ./src
COPY frontend/tests ./tests
RUN npm run check

FROM --platform=$TARGETPLATFORM python:3.12-slim AS runtime
ARG TARGETPLATFORM
ARG TARGETOS=linux
ARG TARGETARCH
ARG PIP_INDEX_URL=""
ARG PIP_TRUSTED_HOST=""

LABEL org.opencontainers.image.title="AeroFlow Dispatch National OCC" \
      org.opencontainers.image.version="10.0.0" \
      org.opencontainers.image.description="China National Unified OCC Flight Dispatch Platform (Multi-Arch Xinchuang Air-Gap Runtime)" \
      aeroflow.xinchuang.arch="${TARGETARCH}" \
      aeroflow.compliance="CCAR-121-R7"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AEROFLOW_HOST=0.0.0.0 \
    AEROFLOW_PORT=8765 \
    AEROFLOW_ALLOW_HOT_RELOAD=false \
    AEROFLOW_AIRGAP_MODE=true \
    AEROFLOW_TARGET_ARCH=${TARGETARCH} \
    AEROFLOW_DATA_DIR=/var/lib/aeroflow

WORKDIR /app

# Create deterministic non-root runtime user (UID/GID 10001) and writable state directory
RUN addgroup --system --gid 10001 aeroflow \
    && adduser --system --uid 10001 --ingroup aeroflow --home /app aeroflow \
    && mkdir -p /var/lib/aeroflow \
    && chown -R 10001:10001 /var/lib/aeroflow

COPY pyproject.toml requirements.txt requirements.lock ./
# All runtime dependencies (including PG/openGauss/Kingbase psycopg3, Redis Streams, S3 Object Lock boto3)
# are baked into the image at build time so the container requires zero outbound network access at runtime.
RUN PIP_ARGS="--no-cache-dir" \
    && if [ -n "${PIP_INDEX_URL}" ]; then PIP_ARGS="${PIP_ARGS} --index-url ${PIP_INDEX_URL}"; fi \
    && if [ -n "${PIP_TRUSTED_HOST}" ]; then PIP_ARGS="${PIP_ARGS} --trusted-host ${PIP_TRUSTED_HOST}"; fi \
    && pip install ${PIP_ARGS} -r requirements.lock \
       "psycopg[binary]==3.2.6" \
       "psycopg-pool==3.2.6" \
       "redis==5.2.1" \
       "boto3==1.35.99"

COPY aeroflow ./aeroflow
COPY data ./data
COPY workflows ./workflows
COPY web ./web
COPY run.py ./
COPY --from=frontend-builder /build/web/dist ./web/dist

RUN chown -R 10001:10001 /app

# Numeric UID/GID satisfies Kubernetes PodSecurity restricted runAsNonRoot enforcement
USER 10001:10001
VOLUME ["/var/lib/aeroflow"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/readyz', timeout=3)" || exit 1

# Default entrypoint runs API Gateway; override CMD to ["python3", "-m", "aeroflow.worker"] for compute workers
CMD ["python3", "run.py"]
