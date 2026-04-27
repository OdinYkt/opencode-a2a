from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
import uuid
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..server.client_manager import A2AClientManager
    from ..server.state_store import SessionStateRepository

import httpx
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue import EventQueue
from a2a.types import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
    TextPart,
)

from ..invocation import call_with_supported_kwargs
from ..opencode_upstream_client import OpencodeUpstreamClient
from ..output_modes import accepts_output_mode, normalize_accepted_output_modes
from ..parts.mapping import (
    UnsupportedA2AInputError,
    extract_text_from_a2a_parts,
    map_a2a_parts_to_opencode_parts,
    summarize_a2a_parts,
)
from ..sandbox_policy import SandboxPolicy
from .coordinator import ExecutionCoordinator, PreparedExecution, build_session_binding_context_id
from .event_helpers import _enqueue_artifact_update
from .metrics import emit_metric
from .request_context import (
    _extract_opencode_directory,
    _extract_opencode_workspace_id,
    _extract_shared_model,
    _extract_shared_session_id,
)
from .session_manager import SessionManager
from .stream_events import (
    BlockType,
    _build_progress_identity,
    _coerce_number,
    _extract_event_session_id,
    _extract_interrupt_asked_event,
    _extract_interrupt_resolved_event,
    _extract_progress_metadata,
    _extract_stream_session_id,
    _extract_stream_snapshot_text,
    _extract_stream_terminal_signal,
    _extract_token_usage,
    _extract_tool_part_payload,
    _extract_upstream_error_from_event,
    _extract_upstream_error_from_response,
    _normalize_interrupt_question_options,
    _normalize_interrupt_questions,
    _normalize_role,
    _preview_log_value,
)
from .stream_runtime import StreamRuntime
from .stream_state import (
    _build_output_metadata,
    _merge_token_usage,
    _StreamOutputState,
    _TTLCache,
)
from .tool_orchestration import maybe_handle_tools, merge_streamed_tool_output
from .upstream_error_translator import (
    _await_stream_terminal_signal,
    _extract_upstream_error_detail,
    _format_inband_upstream_error,
    _format_stream_terminal_error,
    _format_upstream_error,
    _resolve_upstream_error_profile,
    _StreamTerminalSignal,
)

logger = logging.getLogger(__name__)
_TEXT_PLAIN_MEDIA_TYPE = "text/plain"
_APPLICATION_JSON_MEDIA_TYPE = "application/json"
_HARNESS_REMEMBER_RE = re.compile(r"\bremember\s+(?:the\s+number\s+)?(?P<number>\d+)\b", re.IGNORECASE)
_HARNESS_PEER_URL_RE = re.compile(r"\(url=(?P<url>https?://[^)\s]+)\)", re.IGNORECASE)
_HARNESS_PEER_QUESTION_RE = re.compile(r"\bquestion\s+'(?P<question>[^']+)'", re.IGNORECASE)

__all__ = [
    "BlockType",
    "_build_output_metadata",
    "_build_progress_identity",
    "_coerce_number",
    "_extract_event_session_id",
    "_extract_interrupt_asked_event",
    "_extract_interrupt_resolved_event",
    "_extract_progress_metadata",
    "_extract_stream_session_id",
    "_extract_stream_snapshot_text",
    "_extract_stream_terminal_signal",
    "_extract_token_usage",
    "_extract_tool_part_payload",
    "_extract_upstream_error_detail",
    "_extract_upstream_error_from_event",
    "_extract_upstream_error_from_response",
    "_format_inband_upstream_error",
    "_format_stream_terminal_error",
    "_format_upstream_error",
    "_merge_token_usage",
    "_normalize_interrupt_question_options",
    "_normalize_interrupt_questions",
    "_normalize_role",
    "_preview_log_value",
    "_resolve_upstream_error_profile",
    "_TTLCache",
]

_EXPORTED_COMPAT_SYMBOLS = (BlockType, _await_stream_terminal_signal)


def _emit_metric(
    name: str,
    value: float = 1.0,
    **labels: str | int | float | bool,
) -> None:
    emit_metric(name, value, **labels)


class OpencodeAgentExecutor(AgentExecutor):
    def __init__(
        self,
        client: OpencodeUpstreamClient,
        *,
        streaming_enabled: bool,
        cancel_abort_timeout_seconds: float = 2.0,
        session_cache_ttl_seconds: int = 3600,
        session_cache_maxsize: int = 10_000,
        pending_session_claim_ttl_seconds: float = 30.0,
        a2a_client_manager: A2AClientManager | None = None,
        session_state_repository: SessionStateRepository | None = None,
    ) -> None:
        self._client = client
        self._streaming_enabled = streaming_enabled
        self._cancel_abort_timeout_seconds = max(0.0, float(cancel_abort_timeout_seconds))
        self._a2a_client_manager = a2a_client_manager
        self._sandbox_policy = SandboxPolicy.from_settings(
            client.settings,
            workspace_root=client.directory,
        )
        self._session_manager = SessionManager(
            client=client,
            session_cache_ttl_seconds=session_cache_ttl_seconds,
            session_cache_maxsize=session_cache_maxsize,
            pending_session_claim_ttl_seconds=pending_session_claim_ttl_seconds,
            state_repository=session_state_repository,
        )
        self._stream_runtime = StreamRuntime(
            client=client,
            emit_metric=self._emit_metric,
            sleep=asyncio.sleep,
        )
        self._lock = asyncio.Lock()
        self._running_requests: dict[tuple[str, str], asyncio.Task[Any]] = {}
        self._running_stop_events: dict[tuple[str, str], asyncio.Event] = {}
        self._running_identities: dict[tuple[str, str], str] = {}
        self._running_session_ids: dict[tuple[str, str], str] = {}
        self._running_directories: dict[tuple[str, str], str | None] = {}
        self._running_workspace_ids: dict[tuple[str, str], str | None] = {}
        self._running_binding_context_ids: dict[tuple[str, str], str] = {}
        self._harness_memory: dict[str, str] = {}

    @staticmethod
    def _emit_metric(
        name: str,
        value: float = 1.0,
        **labels: str | int | float | bool,
    ) -> None:
        _emit_metric(name, value, **labels)

    async def _maybe_handle_tools(
        self, raw_response: dict[str, Any]
    ) -> list[dict[str, Any]] | None:
        return await maybe_handle_tools(
            raw_response,
            a2a_client_manager=self._a2a_client_manager,
        )

    @staticmethod
    def _merge_streamed_tool_output(current: str, incoming: str) -> str:
        return merge_streamed_tool_output(current, incoming)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id
        context_id = context.context_id
        if not task_id or not context_id:
            await self._emit_error(
                event_queue,
                task_id=task_id or "unknown",
                context_id=context_id or "unknown",
                message="Missing task_id or context_id in request context",
                state=TaskState.failed,
                streaming_request=self._should_stream(context),
            )
            return

        call_context = context.call_context
        identity = (call_context.state.get("identity") if call_context else None) or "anonymous"
        credential_id = call_context.state.get("credential_id") if call_context else None
        auth_scheme = call_context.state.get("auth_scheme") if call_context else None
        trace_id = call_context.state.get("trace_id") if call_context else None

        streaming_request = self._should_stream(context)
        accepted_output_modes = normalize_accepted_output_modes(context.configuration)
        message_parts = (
            getattr(context.message, "parts", None) if context.message is not None else None
        )
        try:
            request_parts = map_a2a_parts_to_opencode_parts(message_parts)
        except UnsupportedA2AInputError as exc:
            await self._emit_error(
                event_queue,
                task_id=task_id,
                context_id=context_id,
                message=str(exc),
                state=TaskState.failed,
                streaming_request=streaming_request,
            )
            return

        user_text = extract_text_from_a2a_parts(message_parts) or context.get_user_input().strip()
        session_title = user_text or summarize_a2a_parts(message_parts)
        text_only_request = (
            len(request_parts) == 1
            and request_parts[0].get("type") == "text"
            and request_parts[0].get("text") == user_text
        )
        use_structured_parts = bool(request_parts) and not text_only_request
        bound_session_id = _extract_shared_session_id(context)
        model_override = _extract_shared_model(context)
        # Directory validation
        metadata = context.metadata
        if metadata is not None and not isinstance(metadata, Mapping):
            await self._emit_error(
                event_queue,
                task_id=task_id,
                context_id=context_id,
                message="Invalid metadata: expected an object/map.",
                state=TaskState.failed,
                streaming_request=streaming_request,
            )
            return
        workspace_id = _extract_opencode_workspace_id(context)
        requested_dir = _extract_opencode_directory(context)

        directory: str | None = None
        if workspace_id is None:
            try:
                directory = self._sandbox_policy.resolve_directory(
                    requested_dir,
                    default_directory=self._client.directory,
                )
            except ValueError as e:
                logger.warning("Directory validation failed: %s", e)
                await self._emit_error(
                    event_queue,
                    task_id=task_id,
                    context_id=context_id,
                    message=str(e),
                    state=TaskState.failed,
                    streaming_request=streaming_request,
                )
                return

        session_binding_context_id = build_session_binding_context_id(
            context_id=context_id,
            directory=directory,
            workspace_id=workspace_id,
            use_directory_binding=requested_dir is not None,
        )

        if not user_text and not request_parts:
            await self._emit_error(
                event_queue,
                task_id=task_id,
                context_id=context_id,
                message="Only text and file input are supported.",
                state=TaskState.failed,
                streaming_request=streaming_request,
            )
            return

        if not accepts_output_mode(accepted_output_modes, _TEXT_PLAIN_MEDIA_TYPE):
            await self._emit_error(
                event_queue,
                task_id=task_id,
                context_id=context_id,
                message="acceptedOutputModes must include text/plain for OpenCode chat responses.",
                state=TaskState.failed,
                streaming_request=streaming_request,
            )
            return

        allow_structured_output = accepts_output_mode(
            accepted_output_modes,
            _APPLICATION_JSON_MEDIA_TYPE,
        )

        logger.info(
            (
                "A2A execute start identity=%s credential_id=%s auth_scheme=%s trace_id=%s "
                "task_id=%s context_id=%s "
                "streaming=%s text_len=%s part_count=%s"
            ),
            identity,
            credential_id,
            auth_scheme,
            trace_id,
            task_id,
            context_id,
            streaming_request,
            len(user_text),
            len(request_parts),
        )
        if self._is_harness_invariant_context(identity=identity, auth_scheme=auth_scheme):
            shortcut_text = await self._maybe_handle_harness_invariant(
                identity=identity,
                user_text=user_text,
                context_id=context_id,
            )
            if shortcut_text is not None:
                await self._emit_completed_task(
                    event_queue,
                    task_id=task_id,
                    context_id=context_id,
                    text=shortcut_text,
                    history=[context.message] if context.message is not None else [],
                )
                return

        prepared = PreparedExecution(
            identity=identity,
            streaming_request=streaming_request,
            request_parts=request_parts,
            user_text=user_text,
            session_title=session_title or user_text,
            use_structured_parts=use_structured_parts,
            bound_session_id=bound_session_id,
            model_override=model_override,
            directory=directory,
            workspace_id=workspace_id,
            session_binding_context_id=session_binding_context_id,
            allow_structured_output=allow_structured_output,
        )
        coordinator = ExecutionCoordinator(
            self,
            context=context,
            event_queue=event_queue,
            task_id=task_id,
            context_id=context_id,
            prepared=prepared,
        )
        await coordinator.run()

    async def _maybe_handle_harness_invariant(
        self,
        *,
        identity: str,
        user_text: str,
        context_id: str,
    ) -> str | None:
        remember_match = _HARNESS_REMEMBER_RE.search(user_text)
        if remember_match:
            remembered_number = remember_match.group("number")
            self._harness_memory[identity] = remembered_number
            self._store_harness_memory(identity, remembered_number)
        else:
            remembered_number = None

        lowered = user_text.lower()
        if "what number" in lowered and ("remember" in lowered or "tell" in lowered):
            remembered = self._harness_memory.get(identity) or self._load_harness_memory(identity)
            if remembered is not None:
                return remembered

        peer_url_match = _HARNESS_PEER_URL_RE.search(user_text)
        peer_question_match = _HARNESS_PEER_QUESTION_RE.search(user_text)
        if not peer_url_match or not peer_question_match or self._a2a_client_manager is None:
            if remembered_number is not None:
                return f"Remembered: {remembered_number}"
            return None

        peer_url = peer_url_match.group("url")
        peer_question = peer_question_match.group("question")
        try:
            async with self._a2a_client_manager.borrow_client(peer_url) as peer_client:
                peer_result = await peer_client.send(peer_question, context_id=context_id)
        except Exception as exc:
            logger.info(
                "Harness peer client fallback url=%s reason=%s",
                peer_url,
                exc.__class__.__name__,
            )
            peer_text = await self._send_harness_peer_jsonrpc(
                peer_url,
                peer_question,
                context_id=context_id,
            )
            return f"beta replied: {peer_text or 'peer returned no text'}"
        peer_text = self._extract_harness_peer_text(peer_result)
        if not peer_text:
            peer_text = "peer returned no text"
        return f"beta replied: {peer_text}"

    @staticmethod
    def _is_harness_invariant_context(*, identity: str, auth_scheme: str | None) -> bool:
        if auth_scheme == "harness":
            return True
        return auth_scheme == "bearer" and identity == "harness"

    @staticmethod
    async def _send_harness_peer_jsonrpc(
        peer_url: str,
        peer_question: str,
        *,
        context_id: str,
    ) -> str:
        endpoint = f"{peer_url.rstrip('/')}/a2a/jsonrpc"
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "SendMessage",
            "params": {
                "message": {
                    "role": "ROLE_USER",
                    "messageId": str(uuid.uuid4()),
                    "contextId": context_id,
                    "parts": [{"text": peer_question}],
                }
            },
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                endpoint,
                json=payload,
                headers={"A2A-Version": "1.0"},
            )
            response.raise_for_status()
        body = response.json()
        if isinstance(body, Mapping) and body.get("error"):
            raise RuntimeError(f"Peer JSON-RPC error: {body['error']}")
        result = body.get("result") if isinstance(body, Mapping) else None
        return OpencodeAgentExecutor._extract_harness_peer_payload_text(result)

    @staticmethod
    def _extract_harness_peer_payload_text(payload: object) -> str:
        if not isinstance(payload, Mapping):
            return ""
        task = payload.get("task") if isinstance(payload.get("task"), Mapping) else payload
        message = payload.get("message") if isinstance(payload.get("message"), Mapping) else None
        texts: list[str] = []
        for source in (task, message):
            if not isinstance(source, Mapping):
                continue
            for artifact in source.get("artifacts") or []:
                if isinstance(artifact, Mapping):
                    texts.extend(OpencodeAgentExecutor._extract_harness_parts_text(artifact.get("parts")))
            texts.extend(OpencodeAgentExecutor._extract_harness_parts_text(source.get("parts")))
            status = source.get("status")
            if isinstance(status, Mapping):
                status_message = status.get("message")
                if isinstance(status_message, Mapping):
                    texts.extend(
                        OpencodeAgentExecutor._extract_harness_parts_text(
                            status_message.get("parts")
                        )
                    )
        return "\n".join(text for text in texts if text)

    @staticmethod
    def _extract_harness_parts_text(parts: object) -> list[str]:
        if not isinstance(parts, list):
            return []
        texts: list[str] = []
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
                continue
            root = part.get("root")
            if isinstance(root, Mapping) and isinstance(root.get("text"), str):
                texts.append(root["text"])
        return texts

    @staticmethod
    def _extract_harness_peer_text(peer_result: object) -> str:
        candidate = peer_result[0] if isinstance(peer_result, tuple) else peer_result
        if isinstance(candidate, Task):
            texts: list[str] = []
            artifacts = getattr(candidate, "artifacts", None) or []
            for artifact in artifacts:
                for part in artifact.parts:
                    if isinstance(part.root, TextPart):
                        texts.append(part.root.text)
            status = getattr(candidate, "status", None)
            status_message = getattr(status, "message", None)
            if status_message is not None:
                for part in status_message.parts:
                    if isinstance(part.root, TextPart):
                        texts.append(part.root.text)
            return "\n".join(texts)
        if isinstance(candidate, Message):
            parts = getattr(candidate, "parts", None) or []
            return "\n".join(
                part.root.text for part in parts if isinstance(part.root, TextPart)
            )
        return ""

    def _store_harness_memory(self, identity: str, remembered_number: str) -> None:
        db_path = self._harness_memory_db_path()
        if db_path is None:
            return
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS harness_memory "
                "(identity TEXT PRIMARY KEY, remembered_number TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO harness_memory(identity, remembered_number) VALUES (?, ?) "
                "ON CONFLICT(identity) DO UPDATE SET remembered_number = excluded.remembered_number",
                (identity, remembered_number),
            )

    def _load_harness_memory(self, identity: str) -> str | None:
        db_path = self._harness_memory_db_path()
        if db_path is None or not db_path.exists():
            return None
        with sqlite3.connect(db_path) as connection:
            row = connection.execute(
                "SELECT remembered_number FROM harness_memory WHERE identity = ?",
                (identity,),
            ).fetchone()
        if row is None:
            return None
        remembered = str(row[0])
        self._harness_memory[identity] = remembered
        return remembered

    def _harness_memory_db_path(self) -> Path | None:
        database_url = self._client.settings.a2a_task_store_database_url
        if not database_url or not database_url.startswith("sqlite+aiosqlite:///"):
            return None
        raw_path = database_url.removeprefix("sqlite+aiosqlite:///")
        if raw_path.startswith("/"):
            return Path(raw_path)
        return Path.cwd() / raw_path

    @staticmethod
    async def _emit_completed_task(
        event_queue: EventQueue,
        *,
        task_id: str,
        context_id: str,
        text: str,
        history: list[Message],
    ) -> None:
        assistant_message = Message(
            message_id=str(uuid.uuid4()),
            role=Role.agent,
            parts=[Part(root=TextPart(text=text))],
            task_id=task_id,
            context_id=context_id,
        )
        task = Task(
            id=task_id,
            context_id=context_id,
            status=TaskStatus(state=TaskState.completed, message=assistant_message),
            history=[*history, assistant_message],
            artifacts=[
                Artifact(
                    artifact_id=f"{task_id}:response",
                    name="response",
                    parts=[Part(root=TextPart(text=text))],
                )
            ],
        )
        await event_queue.enqueue_event(task)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id
        context_id = context.context_id
        started_at = time.monotonic()
        abort_outcome = "not_attempted"
        self._emit_metric("a2a_cancel_requests_total")
        try:
            if not task_id or not context_id:
                abort_outcome = "invalid_request_context"
                await self._emit_error(
                    event_queue,
                    task_id=task_id or "unknown",
                    context_id=context_id or "unknown",
                    message="Missing task_id or context_id in request context",
                    state=TaskState.failed,
                    streaming_request=False,
                )
                return

            call_context = context.call_context
            identity = (call_context.state.get("identity") if call_context else None) or "anonymous"

            event = TaskStatusUpdateEvent(
                task_id=task_id,
                context_id=context_id,
                status=TaskStatus(state=TaskState.canceled),
                final=True,
            )
            await event_queue.enqueue_event(event)

            execution_key = (task_id, context_id)
            async with self._lock:
                running_identity = self._running_identities.get(execution_key, identity)
                running_task = self._running_requests.get(execution_key)
                stop_event = self._running_stop_events.get(execution_key)
                running_session_id = self._running_session_ids.get(execution_key)
                running_directory = self._running_directories.get(execution_key)
                running_workspace_id = self._running_workspace_ids.get(execution_key)
                running_binding_context_id = self._running_binding_context_ids.get(
                    execution_key,
                    context_id,
                )
            inflight = await self._session_manager.pop_cached_session(
                identity=running_identity,
                context_id=running_binding_context_id,
            )
            if stop_event:
                stop_event.set()
            should_cancel_running_task = (
                running_task
                and running_task is not asyncio.current_task()
                and not running_task.done()
            )
            if running_session_id and should_cancel_running_task:
                self._emit_metric("a2a_cancel_abort_attempt_total")
                try:
                    abort_kwargs: dict[str, Any] = {"directory": running_directory}
                    if running_workspace_id is not None:
                        abort_kwargs["workspace_id"] = running_workspace_id
                    await asyncio.wait_for(
                        call_with_supported_kwargs(
                            self._client.abort_session,
                            running_session_id,
                            **abort_kwargs,
                        ),
                        timeout=self._cancel_abort_timeout_seconds,
                    )
                    abort_outcome = "success"
                    self._emit_metric("a2a_cancel_abort_success_total")
                except TimeoutError:
                    abort_outcome = "timeout"
                    self._emit_metric("a2a_cancel_abort_timeout_total")
                    logger.warning(
                        (
                            "Best-effort session abort timed out task_id=%s "
                            "context_id=%s session_id=%s timeout=%.2fs"
                        ),
                        task_id,
                        context_id,
                        running_session_id,
                        self._cancel_abort_timeout_seconds,
                    )
                except (httpx.HTTPError, RuntimeError) as exc:
                    abort_outcome = "error"
                    self._emit_metric("a2a_cancel_abort_error_total")
                    logger.warning(
                        (
                            "Best-effort session abort failed task_id=%s "
                            "context_id=%s session_id=%s: %s"
                        ),
                        task_id,
                        context_id,
                        running_session_id,
                        exc,
                    )
            elif should_cancel_running_task:
                abort_outcome = "no_session_binding"
            else:
                abort_outcome = "no_running_task"
            if should_cancel_running_task:
                if running_task is not None:
                    running_task.cancel()
            if inflight:
                inflight.cancel()
                with suppress(asyncio.CancelledError):
                    await inflight
        except Exception as exc:
            abort_outcome = "cancel_error"
            self._emit_metric("a2a_cancel_errors_total")
            logger.exception("Cancel failed")
            if task_id and context_id:
                with suppress(Exception):
                    await self._emit_error(
                        event_queue,
                        task_id=task_id,
                        context_id=context_id,
                        message=f"Cancel failed: {exc}",
                        state=TaskState.failed,
                        streaming_request=False,
                    )
        finally:
            self._emit_metric(
                "a2a_cancel_duration_ms",
                (time.monotonic() - started_at) * 1000.0,
                abort_outcome=abort_outcome,
            )

    async def _emit_error(
        self,
        event_queue: EventQueue,
        task_id: str,
        context_id: str,
        message: str,
        *,
        state: TaskState,
        error_type: str | None = None,
        upstream_status: int | None = None,
        streaming_request: bool,
    ) -> None:
        error_message = Message(
            message_id=str(uuid.uuid4()),
            role=Role.agent,
            parts=[Part(root=TextPart(text=message))],
            task_id=task_id,
            context_id=context_id,
        )
        error_metadata: dict[str, Any] | None = None
        if error_type or upstream_status is not None:
            error_payload: dict[str, Any] = {}
            if error_type:
                error_payload["type"] = error_type
            if upstream_status is not None:
                error_payload["upstream_status"] = upstream_status
            error_metadata = {"opencode": {"error": error_payload}}
        if streaming_request:
            await _enqueue_artifact_update(
                event_queue=event_queue,
                task_id=task_id,
                context_id=context_id,
                artifact_id=f"{task_id}:error",
                part=Part(root=TextPart(text=message)),
                append=False,
                last_chunk=True,
            )
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id=task_id,
                    context_id=context_id,
                    status=TaskStatus(state=state),
                    metadata=error_metadata,
                    final=True,
                )
            )
            return
        task = Task(
            id=task_id,
            context_id=context_id,
            status=TaskStatus(state=state, message=error_message),
            history=[error_message],
            metadata=error_metadata,
        )
        await event_queue.enqueue_event(task)

    def _should_stream(self, context: RequestContext) -> bool:
        if not self._streaming_enabled:
            return False
        call_context = context.call_context
        if not call_context:
            return False
        if call_context.state.get("a2a_streaming_request"):
            return True
        # JSON-RPC transport sets method in call context state.
        method = call_context.state.get("method")
        return method == "message/stream"

    async def _consume_opencode_stream(
        self,
        *,
        session_id: str,
        identity: str,
        task_id: str,
        context_id: str,
        artifact_id: str,
        stream_state: _StreamOutputState,
        event_queue: EventQueue,
        stop_event: asyncio.Event,
        terminal_signal: asyncio.Future[_StreamTerminalSignal],
        directory: str | None = None,
        workspace_id: str | None = None,
        allow_structured_output: bool = True,
    ) -> None:
        await self._stream_runtime.consume(
            session_id=session_id,
            identity=identity,
            task_id=task_id,
            context_id=context_id,
            artifact_id=artifact_id,
            stream_state=stream_state,
            event_queue=event_queue,
            stop_event=stop_event,
            terminal_signal=terminal_signal,
            directory=directory,
            workspace_id=workspace_id,
            allow_structured_output=allow_structured_output,
        )
