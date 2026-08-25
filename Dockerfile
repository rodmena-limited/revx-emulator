# Build stage: resolve and install the locked environment with uv on Python 3.12
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# Runtime stage: python:3.12-slim, non-root, uvicorn via the package CLI
FROM python:3.12-slim-bookworm
RUN useradd -m -u 1001 revx
WORKDIR /app
COPY --from=builder --chown=revx:revx /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER revx
EXPOSE 8305
# Mount a keys.json at /app/keys.json (api_key -> Ed25519 public key PEM) to enable authenticated routes.
CMD ["revx-emulator", "serve", "--host", "0.0.0.0", "--port", "8305", "--keys", "/app/keys.json", "--keys-optional"]
