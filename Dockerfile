# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base

RUN pip install --no-cache-dir uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

WORKDIR /app

# ---------------------------------------------------------------------------
# deps – third-party packages (layer cached until the lock changes)
# ---------------------------------------------------------------------------
FROM base AS deps

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# ---------------------------------------------------------------------------
# app – H2Sync server and web interface
# ---------------------------------------------------------------------------
FROM deps AS app

COPY README.md ./
COPY src/ src/
RUN uv sync --frozen --no-dev

# /config: servers, logins and per-player settings. /devices: one folder per
# mounted player (the host mounts them; see deploy/).
ENV PATH="/app/.venv/bin:$PATH" \
    H2SYNC_HOME=/config \
    H2SYNC_DEVICES_DIR=/devices \
    H2SYNC_SCAN_VOLUMES=false \
    H2SYNC_HOST=0.0.0.0 \
    H2SYNC_PORT=8080
VOLUME ["/config"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=3)"

CMD ["h2sync", "serve"]
