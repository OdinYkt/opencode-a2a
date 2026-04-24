from pathlib import Path


def _read_text(path: str) -> str:
    file_path = Path(path)
    if not file_path.exists():
        return ""
    return file_path.read_text()


DOCTOR_TEXT = _read_text("scripts/doctor.sh")
CONFORMANCE_TEXT = _read_text("scripts/conformance.sh")
DEPENDENCY_HEALTH_TEXT = _read_text("scripts/dependency_health.sh")
HEALTH_COMMON_TEXT = _read_text("scripts/health_common.sh")
SMOKE_TEST_TEXT = _read_text("scripts/smoke_test_built_cli.sh")
COVERAGE_GATE_TEXT = _read_text("scripts/check_coverage.py")
SCRIPTS_INDEX_TEXT = _read_text("scripts/README.md")
PYPROJECT_TEXT = _read_text("pyproject.toml")
DEPENDABOT_TEXT = _read_text(".github/dependabot.yml")
DOCKERFILE_TEXT = _read_text("Dockerfile")
DOCKER_ENTRYPOINT_TEXT = _read_text("docker/entrypoint.sh")


def test_shared_repo_health_prerequisites_live_in_common_helper() -> None:
    assert "run_shared_repo_health_prerequisites()" in HEALTH_COMMON_TEXT
    assert 'echo "[${label}] sync locked environment"' in HEALTH_COMMON_TEXT
    assert 'echo "[${label}] verify dependency compatibility"' in HEALTH_COMMON_TEXT
    assert "uv sync --all-extras --frozen" in HEALTH_COMMON_TEXT
    assert "uv pip check" in HEALTH_COMMON_TEXT


def test_doctor_keeps_local_regression_scope() -> None:
    assert 'source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/health_common.sh"' in DOCTOR_TEXT
    assert 'run_shared_repo_health_prerequisites "doctor"' in DOCTOR_TEXT
    assert "uv run pre-commit run --all-files" in DOCTOR_TEXT
    assert "uv run mypy src/opencode_a2a" in DOCTOR_TEXT
    assert "uv run pytest" in DOCTOR_TEXT
    assert "uv run python ./scripts/check_coverage.py" in DOCTOR_TEXT
    assert "uv build --no-sources" in DOCTOR_TEXT
    assert "bash ./scripts/smoke_test_built_cli.sh dist/opencode_a2a-*.whl" in DOCTOR_TEXT
    assert "uv pip list --outdated" not in DOCTOR_TEXT
    assert "uv run pip-audit" not in DOCTOR_TEXT


def test_dependency_health_keeps_dependency_review_scope() -> None:
    assert (
        'source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/health_common.sh"'
        in DEPENDENCY_HEALTH_TEXT
    )
    assert 'run_shared_repo_health_prerequisites "dependency-health"' in DEPENDENCY_HEALTH_TEXT
    assert "uv pip list --outdated" in DEPENDENCY_HEALTH_TEXT
    assert "uv run pip-audit" in DEPENDENCY_HEALTH_TEXT
    assert "uv run pytest" not in DEPENDENCY_HEALTH_TEXT
    assert "uv run pre-commit run --all-files" not in DEPENDENCY_HEALTH_TEXT


def test_scripts_index_documents_split_health_entrypoints() -> None:
    assert "local development regression entrypoint" in SCRIPTS_INDEX_TEXT
    assert "external A2A conformance experiment entrypoint" in SCRIPTS_INDEX_TEXT
    assert "dependency review entrypoint" in SCRIPTS_INDEX_TEXT
    assert "health_common.sh" in SCRIPTS_INDEX_TEXT
    assert "built-wheel smoke test" in SCRIPTS_INDEX_TEXT
    assert "single weekly grouped Dependabot PR for `uv`" in SCRIPTS_INDEX_TEXT


def test_dependabot_configuration_prefers_a_single_grouped_uv_pr() -> None:
    assert 'package-ecosystem: "uv"' in DEPENDABOT_TEXT
    assert 'package-ecosystem: "github-actions"' not in DEPENDABOT_TEXT
    assert "open-pull-requests-limit: 1" in DEPENDABOT_TEXT
    assert "uv-all-updates" in DEPENDABOT_TEXT


def test_conformance_script_keeps_external_experiment_scope() -> None:
    assert 'run_shared_repo_health_prerequisites "conformance"' in CONFORMANCE_TEXT
    assert "Run the official A2A TCK as a local/manual experiment." in CONFORMANCE_TEXT
    assert "This script is intentionally separate from doctor.sh" in CONFORMANCE_TEXT
    assert "DummyChatOpencodeUpstreamClient" in CONFORMANCE_TEXT
    assert "failed-tests.json" in CONFORMANCE_TEXT


def test_smoke_test_requires_explicit_wheel_selection_when_dist_is_ambiguous() -> None:
    assert 'if [[ "$#" -gt 1 ]]; then' in SMOKE_TEST_TEXT
    assert (
        'artifact_path="${1:-${SMOKE_TEST_ARTIFACT_PATH:-${SMOKE_TEST_WHEEL_PATH:-}}}"'
        in SMOKE_TEST_TEXT
    )
    assert (
        "Multiple built wheels found; pass an explicit artifact path or set "
        "SMOKE_TEST_ARTIFACT_PATH." in SMOKE_TEST_TEXT
    )
    assert 'uv tool install "${artifact_path}" --python "${python_bin}"' in SMOKE_TEST_TEXT


def test_smoke_test_imports_installed_package_before_health_check() -> None:
    assert "find \"${tool_dir}\" \\( -type f -o -type l \\) -path '*/bin/python'" in SMOKE_TEST_TEXT
    assert '"${installed_python}" -c "import opencode_a2a; print(opencode_a2a.__version__)"' in (
        SMOKE_TEST_TEXT
    )


def test_smoke_test_waits_quietly_for_health_and_surfaces_early_exit() -> None:
    assert '"${tool_bin_dir}/opencode-a2a" serve >"${server_log}" 2>&1 &' in SMOKE_TEST_TEXT
    assert "wait_for_health()" in SMOKE_TEST_TEXT
    assert 'if ! kill -0 "${server_pid}" >/dev/null 2>&1; then' in SMOKE_TEST_TEXT
    assert "curl --silent --fail --output /dev/null \\" in SMOKE_TEST_TEXT
    assert '"${health_url}" 2>/dev/null; then' in SMOKE_TEST_TEXT


def test_coverage_policy_tracks_overall_and_critical_file_thresholds() -> None:
    assert "OVERALL_MINIMUM = 90.0" in COVERAGE_GATE_TEXT
    assert '"src/opencode_a2a/execution/executor.py": 90.0' in COVERAGE_GATE_TEXT
    assert '"src/opencode_a2a/server/application.py": 90.0' in COVERAGE_GATE_TEXT
    assert '"src/opencode_a2a/jsonrpc/application.py": 85.0' in COVERAGE_GATE_TEXT
    assert '"src/opencode_a2a/opencode_upstream_client.py": 85.0' in COVERAGE_GATE_TEXT
    assert "--cov-fail-under=90" in PYPROJECT_TEXT
    assert "--cov-report=json:.coverage.json" in PYPROJECT_TEXT


def test_dockerfile_uses_dumb_init_and_container_entrypoint() -> None:
    assert "dumb-init" in DOCKERFILE_TEXT
    assert "COPY docker/entrypoint.sh /usr/local/bin/opencode-a2a-entrypoint.sh" in DOCKERFILE_TEXT
    assert (
        'ENTRYPOINT ["/usr/bin/dumb-init", "--", "/usr/local/bin/opencode-a2a-entrypoint.sh"]'
        in (DOCKERFILE_TEXT)
    )


def test_dockerfile_runs_as_non_root_and_exposes_a2a_port() -> None:
    assert "useradd" in DOCKERFILE_TEXT
    assert "USER opencode" in DOCKERFILE_TEXT
    assert "EXPOSE 8000" in DOCKERFILE_TEXT


def test_docker_entrypoint_validates_required_env_and_bootstraps_model_config() -> None:
    assert (
        'required_vars=("OPENCODE_MODEL" "A2A_STATIC_AUTH_CREDENTIALS" "OPENCODE_WORKSPACE_ROOT")'
        in (DOCKER_ENTRYPOINT_TEXT)
    )
    assert 'if [[ ! -f "${opencode_config_path}" ]]; then' in DOCKER_ENTRYPOINT_TEXT
    assert '"$schema": "https://opencode.ai/config.json"' in DOCKER_ENTRYPOINT_TEXT
    assert '"model": model' in DOCKER_ENTRYPOINT_TEXT


def test_docker_entrypoint_bootstraps_openai_compatible_provider_config_when_requested() -> None:
    assert 'openai_compatible_model = os.environ.get("OPEN_AI_MODEL", "")' in DOCKER_ENTRYPOINT_TEXT
    assert 'openai_compatible_url = os.environ.get("OPEN_AI_URL", "")' in DOCKER_ENTRYPOINT_TEXT
    assert (
        'provider_id, _, model_id = openai_compatible_model.partition("/")'
        in DOCKER_ENTRYPOINT_TEXT
    )
    assert '"npm": "@ai-sdk/openai-compatible"' in DOCKER_ENTRYPOINT_TEXT
    assert '"baseURL": openai_compatible_url' in DOCKER_ENTRYPOINT_TEXT
    assert 'config["provider"] = {' in DOCKER_ENTRYPOINT_TEXT


def test_docker_entrypoint_starts_upstream_then_adapter_with_local_base_url() -> None:
    assert "opencode serve --hostname 127.0.0.1 --port 4096" in DOCKER_ENTRYPOINT_TEXT
    assert 'export OPENCODE_BASE_URL="http://127.0.0.1:4096"' in DOCKER_ENTRYPOINT_TEXT
    assert 'opencode-a2a "$@" &' in DOCKER_ENTRYPOINT_TEXT


def test_docker_entrypoint_waits_for_upstream_and_handles_shutdown() -> None:
    assert "for _ in $(seq 1 150); do" in DOCKER_ENTRYPOINT_TEXT
    assert "python3 - <<'PY'" in DOCKER_ENTRYPOINT_TEXT
    assert "trap handle_term TERM INT" in DOCKER_ENTRYPOINT_TEXT
    assert 'kill "${opencode_pid}" >/dev/null 2>&1 || true' in DOCKER_ENTRYPOINT_TEXT
    assert 'wait "${adapter_pid}"' in DOCKER_ENTRYPOINT_TEXT
