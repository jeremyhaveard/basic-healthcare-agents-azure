# Agent runtime: FastAPI + a2a-sdk, Synthea data baked in at build time.
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY scripts ./scripts
# Download the synthetic Synthea sample (~9 MB zip) and build data/synthea.db.
RUN uv run --no-dev python scripts/load_synthea.py

COPY app ./app

RUN useradd --uid 10001 --no-create-home appuser && chown -R appuser /app
USER 10001
EXPOSE 8000
ENV A2A_BASE_URL=http://localhost:8000
# Request telemetry goes to App Insights; skip per-request access logs (health probes every 10s).
CMD [".venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-access-log"]
