FROM python:3.13-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip wheel --no-cache-dir --wheel-dir /dist .


FROM python:3.13-slim

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/var/lib/opencode-a2a/home \
    XDG_CONFIG_HOME=/var/lib/opencode-a2a/config \
    XDG_DATA_HOME=/var/lib/opencode-a2a/data \
    XDG_STATE_HOME=/var/lib/opencode-a2a/state \
    XDG_CACHE_HOME=/var/lib/opencode-a2a/cache

WORKDIR /workspace

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash ca-certificates curl dumb-init nodejs npm \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g opencode-ai \
    && useradd --create-home --home-dir /var/lib/opencode-a2a/home --shell /bin/bash opencode \
    && mkdir -p /var/lib/opencode-a2a/config /var/lib/opencode-a2a/data /var/lib/opencode-a2a/state /var/lib/opencode-a2a/cache /workspace \
    && chown -R opencode:opencode /var/lib/opencode-a2a /workspace

COPY --from=builder /dist /tmp/dist
RUN pip install --no-cache-dir /tmp/dist/*.whl \
    && rm -rf /tmp/dist

COPY docker/entrypoint.sh /usr/local/bin/opencode-a2a-entrypoint.sh
RUN chmod +x /usr/local/bin/opencode-a2a-entrypoint.sh

USER opencode

EXPOSE 8000

ENTRYPOINT ["/usr/bin/dumb-init", "--", "/usr/local/bin/opencode-a2a-entrypoint.sh"]
