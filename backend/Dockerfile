# syntax=docker/dockerfile:1.7
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

FROM base AS build
COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

FROM base AS runtime
# Base images lag security fixes by days; take the fixed packages now (Trivy gates the build, see build.yml).
# PATCH_DAY (the build date, from build.yml) re-runs this layer daily instead of reusing a stale cached one.
ARG PATCH_DAY=unset
RUN echo "OS packages as of $PATCH_DAY" && apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*
RUN useradd --system --uid 10001 --home /app fp
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/src /app/src
COPY alembic.ini ./
COPY migrations ./migrations
RUN mkdir -p /app/.dev && chown fp /app/.dev
ENV PATH="/app/.venv/bin:$PATH"
USER fp
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
CMD ["uvicorn", "--factory", "factorypulse.api.app:app_factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
