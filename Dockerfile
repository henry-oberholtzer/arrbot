# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY pyproject.toml uv.lock .python-version README.md config.example.toml ./
COPY src ./src

RUN uv sync --locked --no-dev --no-editable


FROM python:3.12-slim-bookworm AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates gosu tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 1000 arrbot \
    && useradd -u 1000 -g 1000 -d /config -s /usr/sbin/nologin arrbot \
    && mkdir -p /config \
    && chown -R arrbot:arrbot /config

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/config.example.toml /app/config.example.toml
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    ARRBOT_CONFIG_DIR=/config \
    ARRBOT_EXAMPLE_CONFIG=/app/config.example.toml \
    PUID=1000 \
    PGID=1000

VOLUME ["/config"]
WORKDIR /config

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["arrbot"]
