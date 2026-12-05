FROM ghcr.io/astral-sh/uv:python3.14-trixie-slim

# Source links the GHCR package to the repository, the rest replaces labels inherited from uv
LABEL org.opencontainers.image.source=https://github.com/s1lentssh/jpkit-sync \
      org.opencontainers.image.title=jpkit-sync \
      org.opencontainers.image.description="Self-hosted Anki sync server and a bridge that reads synced decks" \
      org.opencontainers.image.licenses=AGPL-3.0-or-later

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_DEV=1 UV_PYTHON_DOWNLOADS=0
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-install-project
COPY src src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked

ENV PATH="/app/.venv/bin:$PATH"
VOLUME /data

# One image for both services: the bridge by default, `python -m jpkit_sync.launcher` for sync
CMD ["uvicorn", "jpkit_sync.bridge:app", "--host", "0.0.0.0", "--port", "8000"]
