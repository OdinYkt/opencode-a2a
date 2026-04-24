#!/usr/bin/env bash
set -euo pipefail

required_vars=("OPENCODE_MODEL" "A2A_STATIC_AUTH_CREDENTIALS" "OPENCODE_WORKSPACE_ROOT")
for required_var in "${required_vars[@]}"; do
    if [[ -z "${!required_var:-}" ]]; then
        echo "Missing required env var: ${required_var}" >&2
        exit 1
    fi
done

if [[ ! -d "${OPENCODE_WORKSPACE_ROOT}" ]]; then
    echo "OPENCODE_WORKSPACE_ROOT does not exist: ${OPENCODE_WORKSPACE_ROOT}" >&2
    exit 1
fi

export HOME="${HOME:-/var/lib/opencode-a2a/home}"
export XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-/var/lib/opencode-a2a/config}"
export XDG_DATA_HOME="${XDG_DATA_HOME:-/var/lib/opencode-a2a/data}"
export XDG_STATE_HOME="${XDG_STATE_HOME:-/var/lib/opencode-a2a/state}"
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-/var/lib/opencode-a2a/cache}"
export A2A_HOST="${A2A_HOST:-0.0.0.0}"
export A2A_PORT="${A2A_PORT:-8000}"
export A2A_PUBLIC_URL="${A2A_PUBLIC_URL:-http://127.0.0.1:${A2A_PORT}}"

mkdir -p \
    "${HOME}" \
    "${XDG_CONFIG_HOME}/opencode" \
    "${XDG_DATA_HOME}/opencode" \
    "${XDG_STATE_HOME}/opencode-a2a" \
    "${XDG_CACHE_HOME}/opencode"

if [[ -z "${A2A_TASK_STORE_DATABASE_URL:-}" ]]; then
    export A2A_TASK_STORE_DATABASE_URL="sqlite+aiosqlite:///${XDG_STATE_HOME}/opencode-a2a/opencode-a2a.db"
fi

python3 - <<'PY'
import os
from pathlib import Path

database_url = os.environ.get("A2A_TASK_STORE_DATABASE_URL", "")
prefix = "sqlite+aiosqlite:///"
if database_url.startswith(prefix):
    raw_path = database_url[len(prefix) :]
    db_path = Path(raw_path)
    if not db_path.is_absolute():
        db_path = Path.cwd() / db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
PY

opencode_config_path="${OPENCODE_CONFIG:-${XDG_CONFIG_HOME}/opencode/opencode.json}"
export opencode_config_path
export OPENCODE_CONFIG="${opencode_config_path}"

if [[ ! -f "${opencode_config_path}" ]]; then
    python3 - <<'PY'
import json
import os
from pathlib import Path

config_path = Path(os.environ["OPENCODE_CONFIG"])
model = os.environ["OPENCODE_MODEL"]
config = {
    "$schema": "https://opencode.ai/config.json",
    "model": model,
}

openai_compatible_model = os.environ.get("OPEN_AI_MODEL", "")
openai_compatible_url = os.environ.get("OPEN_AI_URL", "")
if openai_compatible_model and openai_compatible_url:
    provider_id, _, model_id = openai_compatible_model.partition("/")
    if provider_id and model_id:
        config["provider"] = {
            provider_id: {
                "npm": "@ai-sdk/openai-compatible",
                "options": {"baseURL": openai_compatible_url},
                "models": {
                    model_id: {
                        "name": model_id,
                    }
                },
            }
        }

config_path.write_text(json.dumps(config, indent=2) + "\n")
PY
fi

opencode_pid=""
adapter_pid=""

cleanup() {
    if [[ -n "${adapter_pid}" ]]; then
        kill "${adapter_pid}" >/dev/null 2>&1 || true
        wait "${adapter_pid}" || true
    fi
    if [[ -n "${opencode_pid}" ]]; then
        kill "${opencode_pid}" >/dev/null 2>&1 || true
        wait "${opencode_pid}" || true
    fi
}

handle_term() {
    cleanup
    exit 143
}

trap handle_term TERM INT

opencode serve --hostname 127.0.0.1 --port 4096 &
opencode_pid=$!

upstream_ready=0
for _ in $(seq 1 150); do
    if ! kill -0 "${opencode_pid}" >/dev/null 2>&1; then
        wait "${opencode_pid}" || true
        echo "OpenCode upstream exited before becoming ready." >&2
        exit 1
    fi
    if python3 - <<'PY'
import socket

with socket.socket() as sock:
    sock.settimeout(0.2)
    try:
        sock.connect(("127.0.0.1", 4096))
    except OSError:
        raise SystemExit(1)
PY
    then
        upstream_ready=1
        break
    fi
    sleep 0.2
done

if [[ "${upstream_ready}" != "1" ]]; then
    echo "Timed out waiting for OpenCode upstream on 127.0.0.1:4096." >&2
    cleanup
    exit 1
fi

export OPENCODE_BASE_URL="http://127.0.0.1:4096"
opencode-a2a "$@" &
adapter_pid=$!

set +e
while true; do
    if ! kill -0 "${opencode_pid}" >/dev/null 2>&1; then
        wait "${opencode_pid}"
        opencode_status=$?
        echo "OpenCode upstream exited unexpectedly." >&2
        kill "${adapter_pid}" >/dev/null 2>&1 || true
        wait "${adapter_pid}" || true
        exit "${opencode_status}"
    fi
    if ! kill -0 "${adapter_pid}" >/dev/null 2>&1; then
        wait "${adapter_pid}"
        adapter_status=$?
        kill "${opencode_pid}" >/dev/null 2>&1 || true
        wait "${opencode_pid}" || true
        exit "${adapter_status}"
    fi
    sleep 1
done
