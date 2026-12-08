FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONPATH=/app/backend PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium chromium-driver chromium-sandbox nodejs npm libatomic1 xvfb xauth \
    libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
    libjpeg62-turbo libopenjp2-7 fonts-dejavu-core ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
RUN npm install -g @openai/codex@0.172.0
COPY backend/app ./backend/app
COPY backend/alembic ./backend/alembic
COPY alembic.ini ./alembic.ini
COPY vendor/ast-kp-standard ./vendor/ast-kp-standard
RUN mkdir -p /data/documents /data/quotes /data/browser-profiles && useradd --create-home ast && mkdir -p /home/ast/.codex && chown -R ast:ast /app /data/documents /data/quotes /data/browser-profiles /home/ast/.codex
USER ast
CMD ["xvfb-run", "--auto-servernum", "uv", "run", "--no-sync", "python", "-m", "app.mail.worker"]
