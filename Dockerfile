FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS base

FROM base AS codex
RUN apt-get update && apt-get install -y --no-install-recommends npm ca-certificates \
    && npm install --prefix /opt/codex -g @openai/codex@0.172.0

FROM base AS dependencies
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv sync --frozen --no-dev --no-install-project --compile-bytecode

FROM base AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/backend \
    PATH="/app/.venv/bin:${PATH}"
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
    libjpeg62-turbo libopenjp2-7 fonts-dejavu-core fonts-liberation fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home ast \
    && install -d -o ast -g ast /data/documents /data/quotes /data/browser-profiles /home/ast/.codex
COPY --from=dependencies /app/.venv ./.venv

FROM runtime AS browser
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium chromium-sandbox nodejs libatomic1 xvfb xauth \
    && rm -rf /var/lib/apt/lists/*
COPY --from=codex /opt/codex/ /usr/local/

FROM scratch AS source
COPY backend/app /backend/app
COPY backend/alembic /backend/alembic
COPY alembic.ini /alembic.ini
COPY vendor/ast-kp-standard /vendor/ast-kp-standard

FROM runtime AS service
COPY --from=source / ./
USER ast
CMD ["python", "-m", "app.api"]

FROM browser AS worker
COPY --from=source / ./
USER ast
CMD ["xvfb-run", "--auto-servernum", "--server-args=-screen 0 1920x1080x24", "python", "-m", "app.mail.process", "search"]
