# ----------------------------
# Builder Stage
# ----------------------------
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS builder

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libatomic1 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PRISMA_HOME_DIR=/app/.cache/prisma-python
ENV npm_config_cache=/app/.cache/npm

# Network resilience for dependency downloads during the build. uv's default
# 30s HTTP timeout is easy to exceed on slow/flaky links (a stalled wheel
# extraction aborts the entire image build), so raise it and retry, and lower
# download concurrency to reduce socket pressure.
ENV UV_HTTP_TIMEOUT=300 \
    UV_HTTP_RETRIES=5 \
    UV_CONCURRENT_DOWNLOADS=10

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .
RUN uv sync --frozen --no-dev
RUN uv run prisma generate


# ----------------------------
# Runtime Stage
# ----------------------------
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS runtime

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    libatomic1 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -r appuser && useradd -r -g appuser -d /app -s /sbin/nologin appuser \
    && mkdir -p /app/Upload && chown -R appuser:appuser /app

ENV PRISMA_HOME_DIR=/app/.cache/prisma-python
ENV PATH="/app/.venv/bin:$PATH"
ENV UVICORN_RELOAD=false

# Same resilience as the builder: `uv run` at container start (prisma generate,
# migrate) may still touch the index if the environment needs a sync.
ENV UV_HTTP_TIMEOUT=300 \
    UV_HTTP_RETRIES=5 \
    UV_CONCURRENT_DOWNLOADS=10

COPY --from=builder --chown=appuser:appuser /app /app

COPY docker-entrypoint.sh .
RUN chmod +x docker-entrypoint.sh

USER appuser

EXPOSE 8000

CMD ["./docker-entrypoint.sh"]
