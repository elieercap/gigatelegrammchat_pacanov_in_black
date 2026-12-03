FROM python:3.14-alpine AS python-base

FROM python-base AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project --no-build

COPY README.md ./
COPY src/ ./src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

FROM python-base AS runtime
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN addgroup -S bot && adduser -S -G bot bot \
    && install -d -m 700 -o bot -g bot /home/bot-data
COPY --from=builder /app/.venv /app/.venv
ARG GIGABOT_REVISION=""
ENV GIGABOT_REVISION=$GIGABOT_REVISION
USER bot
WORKDIR /home/bot
CMD ["gigatelegrammchat-pacanov-in-black"]
