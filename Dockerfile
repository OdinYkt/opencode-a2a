FROM python:3.13-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY agent-backends/opencode-a2a/pyproject.toml agent-backends/opencode-a2a/README.md ./
COPY agent-backends/opencode-a2a/src ./src
COPY mcp/mempalace /build/mempalace

RUN pip wheel --no-cache-dir --wheel-dir /dist . /build/mempalace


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
    && apt-get install -y --no-install-recommends bash ca-certificates curl dumb-init git gnupg nodejs npm \
    && install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc \
    && chmod a+r /etc/apt/keyrings/docker.asc \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable" \
        > /etc/apt/sources.list.d/docker.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g opencode-ai \
    && mkdir -p /var/lib/opencode-a2a/home /var/lib/opencode-a2a/config /var/lib/opencode-a2a/data /var/lib/opencode-a2a/state /var/lib/opencode-a2a/cache /workspace \
    && chmod -R 0755 /var/lib/opencode-a2a /workspace

COPY --from=builder /dist /tmp/dist
RUN pip install --no-cache-dir --no-deps /tmp/dist/*.whl \
    && rm -rf /tmp/dist

COPY agent-backends/opencode-a2a/docker/entrypoint.sh /usr/local/bin/opencode-a2a-entrypoint.sh
RUN chmod +x /usr/local/bin/opencode-a2a-entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["/usr/bin/dumb-init", "--", "/usr/local/bin/opencode-a2a-entrypoint.sh"]
