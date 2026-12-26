FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS base

FROM base AS codex
RUN apt-get update && apt-get install -y --no-install-recommends npm ca-certificates \
    && npm install --prefix /opt/codex -g @openai/codex@0.172.0

FROM base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONPATH=/app/backend PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium chromium-sandbox nodejs libatomic1 xvfb xauth \
    libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
    libjpeg62-turbo libopenjp2-7 fonts-dejavu-core fonts-liberation fonts-noto-color-emoji ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY --from=codex /opt/codex/ /usr/local/
RUN useradd --create-home ast \
    && install -d -o ast -g ast /data/documents /data/quotes /data/browser-profiles /home/ast/.codex \
    && chown ast:ast /app
COPY --chown=ast:ast backend/app ./backend/app
COPY --chown=ast:ast backend/alembic ./backend/alembic
COPY --chown=ast:ast alembic.ini ./alembic.ini
COPY --chown=ast:ast vendor/ast-kp-standard ./vendor/ast-kp-standard
USER ast
CMD ["xvfb-run", "--auto-servernum", "--server-args=-screen 0 1920x1080x24", "uv", "run", "--no-sync", "python", "-m", "app.mail.worker"]
