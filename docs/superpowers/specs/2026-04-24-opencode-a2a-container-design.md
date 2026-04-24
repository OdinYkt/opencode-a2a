# opencode-a2a Single-Container Runtime Design

## Goal

Add first-party container packaging for `opencode-a2a` where one container starts both:

- `opencode serve` as local upstream on `127.0.0.1:4096`
- `opencode-a2a` as public A2A surface on `0.0.0.0:8000`

Runtime must read model/provider credentials from environment injected at container start with `--env-file .env`, not from committed secrets. Validation must include real A2A requests against running container.

## Scope

In scope:

- Production-oriented `Dockerfile` for one-container local/operator deployment
- Container entrypoint that starts both processes in order and handles shutdown correctly
- Example env contract for runtime configuration without committing secrets
- Repository docs for build/run/verify flow
- Automated regression coverage for new startup scripts where practical
- Manual end-to-end verification by sending real A2A requests to containerized runtime

Out of scope:

- Multi-container orchestration (`docker-compose`, Kubernetes manifests)
- Bundling user secrets into image layers
- Multi-tenant isolation changes
- Reworking OpenCode auth model beyond minimal runtime bootstrap needed for container usage

## Existing Constraints From Repository

- `opencode-a2a` is designed as a two-process deployment: OpenCode upstream plus A2A adapter.
- Upstream provider auth and default model selection belong to OpenCode, not adapter layer.
- A2A runtime auth is configured via `A2A_STATIC_AUTH_CREDENTIALS`.
- `/.well-known/agent-card.json` is public; `/health` is authenticated.
- Deployment/auth changes must update docs alongside code.
- Secrets and `.env` content must never be committed.

## Recommended Approach

Use one image with a small init process plus a shell entrypoint:

1. Container starts under `dumb-init` for signal forwarding and zombie reaping.
2. Entrypoint validates required runtime env.
3. Entrypoint prepares writable runtime directories for OpenCode config/state and SQLite DB.
4. Entrypoint starts `opencode serve` in background bound to `127.0.0.1:4096`.
5. Entrypoint waits until upstream port is reachable.
6. Entrypoint starts `opencode-a2a` in foreground with `OPENCODE_BASE_URL=http://127.0.0.1:4096`.
7. On SIGTERM/SIGINT, entrypoint stops both processes cleanly.

This keeps image simple, avoids adding a full process supervisor, matches repo’s documented architecture, and provides deterministic boot ordering.

## Alternatives Considered

### Option 1: `dumb-init` + shell entrypoint + two processes — Recommended

Pros:

- Small diff
- Easy for Docker users to inspect and debug
- Good enough process management for one foreground + one background service
- Matches repo’s current operator model

Cons:

- Shell entrypoints need careful signal trapping and error handling

### Option 2: `supervisord` / `s6`

Pros:

- Rich process management
- Better restart policies inside container

Cons:

- Extra moving parts
- Bigger image and maintenance surface
- Overkill for current single-upstream/single-adapter runtime

### Option 3: Only containerize adapter, keep OpenCode external

Pros:

- Simplest image

Cons:

- Fails current user goal of “one container”
- Harder operator onboarding and verification

## Detailed Design

### 1. Image Layout

Add:

- `Dockerfile`
- `.dockerignore`
- `docker/entrypoint.sh`
- optional `docker/healthcheck.sh` if health logic becomes large enough to justify a separate script
- docs updates in `README.md` and `docs/guide.md`

Image should:

- Use Python 3.11 or newer matching project requirement
- Install released/runtime dependencies for `opencode-a2a`
- Install OpenCode CLI/runtime needed for `opencode serve`
- Include `curl` or another small HTTP client only if needed for health/wait logic
- Use non-root user when practical, with writable HOME/XDG/state directories inside container

### 2. Runtime Environment Contract

Container runtime reads env from operator-supplied `.env` file via Docker, for example:

```bash
docker run --env-file .env -p 8000:8000 opencode-a2a:local
```

Design contract:

- `.env` stays outside git
- repository may add example env file such as `.env.example` or `docs` snippet, but never real credentials
- provider-specific auth vars are passed through untouched to OpenCode process
- one explicit model-selection env var is added for container bootstrap: `OPENCODE_MODEL`

Required runtime env for documented happy path:

- `OPENCODE_MODEL`
- provider auth env vars required by chosen model provider
- `A2A_STATIC_AUTH_CREDENTIALS`
- `OPENCODE_WORKSPACE_ROOT`

Optional runtime env with safe defaults:

- `A2A_HOST` default `0.0.0.0`
- `A2A_PORT` default `8000`
- `A2A_PUBLIC_URL` default derived from host/port or explicitly required in docs for non-local deploys
- `OPENCODE_BASE_URL` forced internally to `http://127.0.0.1:4096`
- `A2A_TASK_STORE_DATABASE_URL` default to file-backed SQLite path in container state dir
- `A2A_LOG_LEVEL`

### 3. OpenCode Bootstrap Strategy

Container must not assume interactive `opencode auth login`.

Bootstrap rules:

- If provider env vars are present, pass them through to `opencode serve`
- If OpenCode config file for default model does not exist, entrypoint writes minimal config containing configured `OPENCODE_MODEL`
- If config file already exists in mounted state directory, entrypoint must not overwrite it silently
- Docs must explain that persisted HOME/XDG state can still influence runtime behavior, matching existing repository guidance

This keeps bootstrap additive and avoids unexpected credential/config clobbering.

### 4. Process Supervision and Shutdown

Entrypoint responsibilities:

- `set -eu` and fail fast on missing required env
- create runtime directories
- trap `TERM` and `INT`
- launch OpenCode upstream in background
- wait for upstream port availability with timeout
- launch `opencode-a2a` in foreground
- if foreground process exits, terminate upstream and propagate non-zero exit status
- if upstream exits early before adapter starts, fail container startup

Readiness strategy:

- For OpenCode upstream boot, use local TCP port reachability on `127.0.0.1:4096`
- For container smoke verification, use public `/.well-known/agent-card.json`
- For authenticated adapter behavior checks, use real A2A request with configured bearer token

### 5. Workspace and Persistence

Container should separate:

- runtime state directory for OpenCode HOME/XDG files
- SQLite DB path for `opencode-a2a`
- mounted workspace directory exposed through `OPENCODE_WORKSPACE_ROOT`

Recommended docs pathing:

- mount source/workspace read-write as operator choice
- mount state volume if persistence across restarts matters

The design keeps repo workspace and runtime state from being implicitly coupled.

### 6. Health and Verification

Container-level healthcheck should avoid requiring secret-bearing headers when possible. Preferred healthcheck surface:

- `GET /.well-known/agent-card.json` must return `200`

Manual verification sequence:

1. Build image.
2. Start container with `--env-file .env` and workspace mount.
3. Confirm agent card is reachable.
4. Send authenticated A2A `message/send` request.
5. Confirm response contains successful task/message payload rather than auth/connection failure.

If streaming verification is practical in local environment, also send `message:stream` request and confirm at least one artifact/status event sequence.

## Files Expected To Change

### New files

- `Dockerfile`
- `.dockerignore`
- `docker/entrypoint.sh`
- possibly `docker/healthcheck.sh`
- possibly regression test fixture(s) for shell-script contract checks

### Existing files to modify

- `README.md`
- `docs/guide.md`
- maybe `scripts/README.md` if new operator/developer helper script is added
- possibly `tests/scripts/test_script_health_contract.py` or nearby tests if shell script coverage belongs there

## Testing Strategy

### Automated

- Add or extend tests for shell script contract where feasible
  - required env validation
  - startup command composition
  - failure on missing required config
- Run repo baseline validation with `./scripts/doctor.sh`
- Run `bash -n` on any new shell scripts

### Manual end-to-end

- Build container locally
- Start with real `.env` creds and workspace mount
- Hit agent card endpoint
- Send authenticated A2A request to `/v1/message:send`
- Capture response evidence

### Success criteria

- Image builds successfully
- One container starts both processes without manual post-start commands
- Adapter connects to in-container OpenCode upstream
- Model/provider creds from `.env` are sufficient for real request handling
- A2A request receives valid response from containerized runtime
- Docs describe exact operator flow without requiring guesswork

## Risks and Mitigations

### Risk: OpenCode runtime may still prioritize persisted auth/config state over fresh env

Mitigation:

- keep state directories explicit
- document precedence caveat
- avoid overwriting existing config silently

### Risk: two-process shell entrypoint mishandles signals or leaves orphan process

Mitigation:

- use `dumb-init`
- trap signals
- explicitly kill/wait child processes
- add script validation coverage

### Risk: healthcheck passes while authenticated A2A path is broken

Mitigation:

- treat agent-card check as liveness only
- keep real authenticated A2A request in manual verification

### Risk: provider-specific env assumptions become too narrow

Mitigation:

- keep provider env passthrough generic
- only standardize on `OPENCODE_MODEL` for container bootstrap
- document provider-specific creds as operator responsibility

## Implementation Notes For Next Phase

- Follow TDD where code-level behavior is testable before implementation.
- Prefer minimal additive changes; do not re-architect runtime code unless containerization exposes a concrete gap.
- Do not commit `.env` or any real tokens.
- Do not create git commit unless explicitly requested.

## Review Outcome

This design chooses one self-contained container with two managed processes, runtime `.env` injection, additive OpenCode bootstrap, public agent-card health, and real authenticated A2A smoke verification as release gate.
