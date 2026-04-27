from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial
from typing import Any, cast

from a2a.server.apps.jsonrpc.fastapi_app import A2AFastAPIApplication
from a2a.types import (
    A2AError,
    AgentCard,
    InvalidRequestError,
    JSONRPCError,
    JSONRPCRequest,
)
from fastapi.responses import JSONResponse
from starlette.requests import Request
from starlette.responses import Response

from ..opencode_upstream_client import OpencodeUpstreamClient
from .dispatch import (
    CORE_JSONRPC_METHODS,
    ExtensionHandlerContext,
    build_extension_method_registry,
)
from .error_responses import (
    adapt_jsonrpc_error_for_protocol,
    invalid_params_error,
    method_not_supported_error,
)
from .methods import (
    SESSION_CONTEXT_PREFIX,
    _extract_provider_catalog,
    _normalize_model_summaries,
    _normalize_permission_reply,
    _normalize_provider_summaries,
    _parse_question_answers,
    _PromptAsyncValidationError,
    _validate_command_request_payload,
    _validate_prompt_async_format,
    _validate_prompt_async_part,
    _validate_shell_request_payload,
)

logger = logging.getLogger(__name__)


def _agent_card_response_dict(card: AgentCard) -> dict[str, object]:
    payload = card.model_dump(exclude_none=True, by_alias=True)
    if "supportedInterfaces" not in payload:
        protocol_version = payload.get("protocolVersion", "0.3")
        interfaces: list[dict[str, object]] = []
        public_url = payload.get("url")
        preferred_transport = payload.get("preferredTransport")
        if isinstance(public_url, str) and isinstance(preferred_transport, str):
            interfaces.append(
                {
                    "url": public_url,
                    "protocolBinding": preferred_transport,
                    "protocolVersion": protocol_version,
                }
            )
        for interface in payload.get("additionalInterfaces", []):
            if not isinstance(interface, dict):
                continue
            url = interface.get("url")
            transport = interface.get("transport")
            if isinstance(url, str) and isinstance(transport, str):
                interfaces.append(
                    {
                        "url": url,
                        "protocolBinding": transport,
                        "protocolVersion": protocol_version,
                    }
                )
        if interfaces:
            payload["supportedInterfaces"] = interfaces
    return payload


def _is_task_result(payload: object) -> bool:
    return (
        isinstance(payload, dict)
        and isinstance(payload.get("contextId"), str)
        and isinstance(payload.get("status"), dict)
    )


def _v1_role(role: object) -> object:
    if role == "user":
        return "ROLE_USER"
    if role == "agent":
        return "ROLE_AGENT"
    return role


def _v1_task_state(state: object) -> object:
    if not isinstance(state, str):
        return state
    return f"TASK_STATE_{state.upper().replace('-', '_')}"


def _v1_part(part: object) -> object:
    if not isinstance(part, dict):
        return part
    if part.get("kind") == "text" and "text" in part:
        return {"text": part["text"]}
    if part.get("kind") == "data" and "data" in part:
        return {"data": part["data"]}
    return {key: value for key, value in part.items() if key != "kind"}


def _v1_message(message: object) -> object:
    if not isinstance(message, dict):
        return message
    payload = {key: value for key, value in message.items() if key != "kind"}
    if "role" in payload:
        payload["role"] = _v1_role(payload["role"])
    if isinstance(payload.get("parts"), list):
        payload["parts"] = [_v1_part(part) for part in payload["parts"]]
    return payload


def _v1_artifact(artifact: object) -> object:
    if not isinstance(artifact, dict):
        return artifact
    payload = dict(artifact)
    if isinstance(payload.get("parts"), list):
        payload["parts"] = [_v1_part(part) for part in payload["parts"]]
    return payload


def _v1_task(task: object) -> object:
    if not isinstance(task, dict):
        return task
    payload = {key: value for key, value in task.items() if key != "kind"}
    status = payload.get("status")
    if isinstance(status, dict):
        status_payload = dict(status)
        if "state" in status_payload:
            status_payload["state"] = _v1_task_state(status_payload["state"])
        if "message" in status_payload:
            status_payload["message"] = _v1_message(status_payload["message"])
        payload["status"] = status_payload
    if isinstance(payload.get("artifacts"), list):
        payload["artifacts"] = [_v1_artifact(artifact) for artifact in payload["artifacts"]]
    if isinstance(payload.get("history"), list):
        payload["history"] = [_v1_message(message) for message in payload["history"]]
    return payload


def _wrap_v1_send_message_result(payload: object) -> object:
    if _is_task_result(payload):
        return {"task": _v1_task(payload)}
    if isinstance(payload, dict) and payload.get("kind") == "message":
        return {"message": _v1_message(payload)}
    return payload


def _json_response_with_payload(response: JSONResponse, payload: object) -> JSONResponse:
    headers = {
        key: value
        for key, value in response.headers.items()
        if key.lower() not in {"content-length", "content-type"}
    }
    return JSONResponse(
        payload,
        status_code=response.status_code,
        headers=headers,
        media_type=response.media_type,
        background=response.background,
    )


async def _with_v1_send_message_result(response: Response) -> Response:
    if not isinstance(response, JSONResponse):
        return response
    raw_body = response.body
    try:
        payload = json.loads(raw_body)
    except (TypeError, ValueError):
        return response
    if not isinstance(payload, dict) or "result" not in payload:
        return response
    normalized_result = _wrap_v1_send_message_result(payload["result"])
    if normalized_result is payload["result"]:
        return response
    payload = {**payload, "result": normalized_result}
    return _json_response_with_payload(response, payload)


async def _with_v1_task_result(response: Response) -> Response:
    if not isinstance(response, JSONResponse):
        return response
    raw_body = response.body
    try:
        payload = json.loads(raw_body)
    except (TypeError, ValueError):
        return response
    if not isinstance(payload, dict) or "result" not in payload:
        return response
    normalized_result = _v1_task(payload["result"])
    if normalized_result is payload["result"]:
        return response
    payload = {**payload, "result": normalized_result}
    return _json_response_with_payload(response, payload)

__all__ = [
    "SESSION_CONTEXT_PREFIX",
    "_extract_provider_catalog",
    "_normalize_model_summaries",
    "_normalize_permission_reply",
    "_normalize_provider_summaries",
    "_parse_question_answers",
    "_PromptAsyncValidationError",
    "_validate_command_request_payload",
    "_validate_prompt_async_format",
    "_validate_prompt_async_part",
    "_validate_shell_request_payload",
]


class OpencodeSessionManagementJSONRPCApplication(A2AFastAPIApplication):
    """Extend A2A JSON-RPC endpoint with OpenCode session management methods.

    These methods are optional (declared via AgentCard.capabilities.extensions) and do
    not require additional private REST endpoints.
    """

    def __init__(
        self,
        *args: Any,
        upstream_client: OpencodeUpstreamClient,
        methods: dict[str, str],
        protocol_version: str,
        supported_methods: list[str],
        directory_resolver: Callable[[str | None], str | None] | None = None,
        session_claim: Callable[..., Awaitable[bool]] | None = None,
        session_claim_finalize: Callable[..., Awaitable[None]] | None = None,
        session_claim_release: Callable[..., Awaitable[None]] | None = None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self._upstream_client = upstream_client
        self._method_session_status = methods["status"]
        self._method_list_sessions = methods["list_sessions"]
        self._method_get_session = methods["get_session"]
        self._method_get_session_children = methods["get_session_children"]
        self._method_get_session_todo = methods["get_session_todo"]
        self._method_get_session_diff = methods["get_session_diff"]
        self._method_get_session_message = methods["get_session_message"]
        self._method_get_session_messages = methods["get_session_messages"]
        self._method_prompt_async = methods["prompt_async"]
        self._method_command = methods["command"]
        self._method_fork_session = methods["fork"]
        self._method_share_session = methods["share"]
        self._method_unshare_session = methods["unshare"]
        self._method_summarize_session = methods["summarize"]
        self._method_revert_session = methods["revert"]
        self._method_unrevert_session = methods["unrevert"]
        self._method_shell = methods.get("shell")
        self._method_list_providers = methods["list_providers"]
        self._method_list_models = methods["list_models"]
        self._method_list_projects = methods["list_projects"]
        self._method_get_current_project = methods["get_current_project"]
        self._method_list_workspaces = methods["list_workspaces"]
        self._method_create_workspace = methods.get("create_workspace")
        self._method_remove_workspace = methods.get("remove_workspace")
        self._method_list_worktrees = methods["list_worktrees"]
        self._method_create_worktree = methods.get("create_worktree")
        self._method_remove_worktree = methods.get("remove_worktree")
        self._method_reset_worktree = methods.get("reset_worktree")
        self._method_list_permissions = methods["list_permissions"]
        self._method_list_questions = methods["list_questions"]
        self._method_reply_permission = methods["reply_permission"]
        self._method_reply_question = methods["reply_question"]
        self._method_reject_question = methods["reject_question"]
        self._protocol_version = protocol_version
        self._supported_methods = list(supported_methods)
        missing_control_hooks = [
            name
            for name, hook in (
                ("directory_resolver", directory_resolver),
                ("session_claim", session_claim),
                ("session_claim_finalize", session_claim_finalize),
                ("session_claim_release", session_claim_release),
            )
            if hook is None
        ]
        if missing_control_hooks:
            raise ValueError(
                "Control methods require guard hooks: " + ", ".join(sorted(missing_control_hooks))
            )
        self._directory_resolver = cast(Callable[[str | None], str | None], directory_resolver)
        self._session_claim = cast(Callable[..., Awaitable[bool]], session_claim)
        self._session_claim_finalize = cast(Callable[..., Awaitable[None]], session_claim_finalize)
        self._session_claim_release = cast(Callable[..., Awaitable[None]], session_claim_release)
        self._extension_handler_context = ExtensionHandlerContext(
            upstream_client=self._upstream_client,
            method_session_status=self._method_session_status,
            method_list_sessions=self._method_list_sessions,
            method_get_session=self._method_get_session,
            method_get_session_children=self._method_get_session_children,
            method_get_session_todo=self._method_get_session_todo,
            method_get_session_diff=self._method_get_session_diff,
            method_get_session_message=self._method_get_session_message,
            method_get_session_messages=self._method_get_session_messages,
            method_prompt_async=self._method_prompt_async,
            method_command=self._method_command,
            method_fork_session=self._method_fork_session,
            method_share_session=self._method_share_session,
            method_unshare_session=self._method_unshare_session,
            method_summarize_session=self._method_summarize_session,
            method_revert_session=self._method_revert_session,
            method_unrevert_session=self._method_unrevert_session,
            method_shell=self._method_shell,
            method_list_providers=self._method_list_providers,
            method_list_models=self._method_list_models,
            method_list_projects=self._method_list_projects,
            method_get_current_project=self._method_get_current_project,
            method_list_workspaces=self._method_list_workspaces,
            method_create_workspace=self._method_create_workspace,
            method_remove_workspace=self._method_remove_workspace,
            method_list_worktrees=self._method_list_worktrees,
            method_create_worktree=self._method_create_worktree,
            method_remove_worktree=self._method_remove_worktree,
            method_reset_worktree=self._method_reset_worktree,
            method_list_permissions=self._method_list_permissions,
            method_list_questions=self._method_list_questions,
            method_reply_permission=self._method_reply_permission,
            method_reply_question=self._method_reply_question,
            method_reject_question=self._method_reject_question,
            protocol_version=self._protocol_version,
            supported_methods=tuple(self._supported_methods),
            directory_resolver=self._directory_resolver,
            session_claim=self._session_claim,
            session_claim_finalize=self._session_claim_finalize,
            session_claim_release=self._session_claim_release,
            error_response=self._generate_error_response,
            success_response=self._jsonrpc_success_response,
        )
        self._extension_method_registry = build_extension_method_registry(
            self._extension_handler_context
        )

    async def _handle_get_agent_card(self, request: Request) -> JSONResponse:
        del request
        return JSONResponse(_agent_card_response_dict(self.agent_card))

    def _generate_protocol_error_response(
        self,
        request_id: str | int | None,
        error: JSONRPCError | A2AError,
        *,
        protocol_version: str,
    ) -> JSONResponse:
        return self._generate_error_response(
            request_id,
            adapt_jsonrpc_error_for_protocol(protocol_version, error),
        )

    async def _handle_requests(self, request: Request) -> Response:
        # Fast path: sniff method first then either handle here or delegate.
        request_id: str | int | None = None
        negotiated_protocol_version = getattr(
            request.state,
            "a2a_protocol_version",
            self._protocol_version,
        )
        try:
            body = await request.json()
            if isinstance(body, dict):
                request_id = body.get("id")
                if request_id is not None and not isinstance(request_id, str | int):
                    request_id = None

            if not self._allowed_content_length(request):
                return self._generate_protocol_error_response(
                    request_id,
                    A2AError(root=InvalidRequestError(message="Payload too large")),
                    protocol_version=negotiated_protocol_version,
                )

            base_request = JSONRPCRequest.model_validate(body)
        except Exception:
            # Delegate to base implementation for consistent error handling.
            return await super()._handle_requests(request)

        original_method = base_request.method
        extension_spec = self._extension_method_registry.resolve(base_request.method)
        if extension_spec is None:
            if base_request.method in CORE_JSONRPC_METHODS:
                response = await super()._handle_requests(request)
                if (
                    negotiated_protocol_version == "1.0"
                    and original_method == "message/send"
                ):
                    return await _with_v1_send_message_result(response)
                if negotiated_protocol_version == "1.0" and original_method == "tasks/get":
                    return await _with_v1_task_result(response)
                return response
            if base_request.id is None:
                return Response(status_code=204)
            return self._generate_protocol_error_response(
                base_request.id,
                method_not_supported_error(
                    method=base_request.method,
                    supported_methods=self._supported_methods,
                    protocol_version=negotiated_protocol_version,
                ),
                protocol_version=negotiated_protocol_version,
            )

        params = base_request.params or {}
        if not isinstance(params, dict):
            return self._generate_protocol_error_response(
                base_request.id,
                invalid_params_error("params must be an object"),
                protocol_version=negotiated_protocol_version,
            )
        request_context = replace(
            self._extension_handler_context,
            protocol_version=negotiated_protocol_version,
            error_response=partial(
                self._generate_protocol_error_response,
                protocol_version=negotiated_protocol_version,
            ),
        )
        return await extension_spec.handler(
            request_context,
            base_request,
            params,
            request,
        )

    def _jsonrpc_success_response(self, request_id: str | int, result: Any) -> JSONResponse:
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": result,
            }
        )
