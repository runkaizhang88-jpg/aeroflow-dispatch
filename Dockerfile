# ==========================================================================
# AeroFlow Dispatch v2.0 — Multi-Stage Production Container Image
# Stage 1: Strict TypeScript type-check & bundle (Node 22 Alpine)
# Stage 2: Non-root Python 3.12 ASGI Runtime (read-only rootfs safe)
# ==========================================================================

FROM node:22-alpine AS frontend-builder
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/tsconfig.json ./
COPY frontend/src ./src
RUN npm run check

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AEROFLOW_HOST=0.0.0.0 \
    AEROFLOW_PORT=8765 \
    AEROFLOW_DATA_DIR=/var/lib/aeroflow

WORKDIR /app

# Create non-root runtime user and writable state volume
RUN addgroup --system --gid 10001 aeroflow \
    && adduser --system --uid 10001 --ingroup aeroflow --home /app aeroflow \
    && mkdir -p /var/lib/aeroflow \
    && chown -R aeroflow:aeroflow /var/lib/aeroflow

COPY pyproject.toml requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY aeroflow ./aeroflow
COPY data ./data
COPY workflows ./workflows
COPY web ./web
COPY run.py ./
COPY --from=frontend-builder /build/web/dist ./web/dist

RUN chown -R aeroflow:aeroflow /app

USER aeroflow
VOLUME ["/var/lib/aeroflow"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=3)" || exit 1

CMD ["python3", "run.py"]
