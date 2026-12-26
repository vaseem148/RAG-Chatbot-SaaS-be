# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

COPY --from=ghcr.io/astral-sh/uv:0.10.9 /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
ENV PATH="/app/.venv/bin:$PATH"

# The three local models (520 MB, checked by hash) are part of the image, so a new container is ready in seconds.
COPY sanad/__init__.py sanad/__init__.py
COPY sanad/engine sanad/engine
RUN python -c "import asyncio; from sanad.engine.models import LocalModels; m = LocalModels('/models'); asyncio.run(m.prepare()); assert m.ready, m.error"

COPY . .

RUN useradd --create-home --uid 10001 sanad && chown -R sanad:sanad /app
USER sanad

ENV ENV=production \
    HOST=0.0.0.0 \
    PORT=4021 \
    MODELS_DIR=/models \
    FORWARDED_ALLOW_IPS=*

EXPOSE 4021

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/health', timeout=4)"

CMD ["python", "-m", "sanad"]
