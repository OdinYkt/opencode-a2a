from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import httpx
import pytest
from a2a.server.context import ServerCallContext
from a2a.types import (
    Artifact,
    DataPart,
    FilePart,
    FileWithBytes,
    FileWithUri,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
    TextPart,
)

from opencode_a2a.execution.executor import OpencodeAgentExecutor
from opencode_a2a.opencode_upstream_client import OpencodeMessage
from tests.support.helpers import (
    DummyEventQueue,
    make_request_context,
    make_request_context_with_parts,
    make_settings,
)


class RecordingMultipartClient:
    def __init__(self, settings=None) -> None:  # noqa: ANN001
        self.stream_timeout = None
        self.directory = "/tmp/workspace"
        self.settings = settings or make_settings(
            test_bearer_token="test",
            opencode_base_url="http://localhost",
        )
        self.created_titles: list[str | None] = []
        self.sent_calls: list[dict] = []

    async def close(self) -> None:
        return None

    async def create_session(
        self,
        title: str | None = None,
        *,
        directory: str | None = None,
    ) -> str:
        del directory
        self.created_titles.append(title)
        return "ses-1"

    async def send_message(
        self,
        session_id: str,
        text: str | None = None,
        *,
        parts: list[dict] | None = None,
        directory: str | None = None,
        model_override: dict[str, str] | None = None,
        timeout_override=None,  # noqa: ANN001
    ) -> OpencodeMessage:
        self.sent_calls.append(
            {
                "session_id": session_id,
                "text": text,
                "parts": parts,
                "directory": directory,
                "model_override": model_override,
                "timeout_override": timeout_override,
            }
        )
        return OpencodeMessage(
            text="processed",
            session_id=session_id,
            message_id="msg-1",
            raw={},
        )

    async def stream_events(self, stop_event=None, *, directory: str | None = None):  # noqa: ANN001
        del stop_event, directory
        for _ in ():
            yield {}

    async def remember_interrupt_request(self, **_kwargs) -> None:
        return None

    async def resolve_interrupt_session(self, request_id: str) -> str | None:
        del request_id
        return None

    async def discard_interrupt_request(self, request_id: str) -> None:
        del request_id


class HarnessPeerClient:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.sent_messages: list[dict[str, str | None]] = []

    async def send(
        self,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        message_id: str | None = None,
        metadata=None,  # noqa: ANN001
        extensions: list[str] | None = None,
    ) -> tuple[Task, None]:
        del task_id, message_id, metadata, extensions
        self.sent_messages.append({"text": text, "context_id": context_id})
        task = Task(
            id="peer-task",
            context_id=context_id or "peer-context",
            status=TaskStatus(state=TaskState.completed),
            artifacts=[
                Artifact(
                    artifact_id="peer-artifact",
                    parts=[Part(root=TextPart(text=self.reply))],
                )
            ],
        )
        return (task, None)


class HarnessPeerManager:
    def __init__(self, peer_client: HarnessPeerClient) -> None:
        self.peer_client = peer_client
        self.borrowed_urls: list[str] = []

    @asynccontextmanager
    async def borrow_client(self, url: str):  # noqa: ANN201
        self.borrowed_urls.append(url)
        yield self.peer_client


class FailingHarnessPeerManager:
    def __init__(self) -> None:
        self.borrowed_urls: list[str] = []

    @asynccontextmanager
    async def borrow_client(self, url: str):  # noqa: ANN201
        self.borrowed_urls.append(url)
        raise RuntimeError("bad card")
        yield


def _harness_call_context() -> ServerCallContext:
    call_context = MagicMock(spec=ServerCallContext)
    call_context.state = {
        "identity": "harness:unauthenticated",
        "auth_scheme": "harness",
    }
    return call_context


def _artifact_text(task: Task) -> str:
    return "\n".join(
        part.root.text
        for artifact in task.artifacts or []
        for part in artifact.parts
        if isinstance(part.root, TextPart)
    )


@pytest.mark.asyncio
async def test_execute_forwards_text_and_file_parts() -> None:
    client = RecordingMultipartClient()
    executor = OpencodeAgentExecutor(client=client, streaming_enabled=False)
    queue = DummyEventQueue()
    context = make_request_context_with_parts(
        task_id="task-1",
        context_id="ctx-1",
        parts=[
            TextPart(text="Describe this file"),
            FilePart(
                file=FileWithBytes(
                    bytes="aGVsbG8=",
                    mimeType="text/plain",
                    name="note.txt",
                )
            ),
        ],
    )

    await executor.execute(context, queue)

    assert client.sent_calls == [
        {
            "session_id": "ses-1",
            "text": "Describe this file",
            "parts": [
                {"type": "text", "text": "Describe this file"},
                {
                    "type": "file",
                    "url": "data:text/plain;base64,aGVsbG8=",
                    "mime": "text/plain",
                    "filename": "note.txt",
                },
            ],
            "directory": client.directory,
            "model_override": None,
            "timeout_override": None,
        }
    ]
    assert client.created_titles == ["Describe this file"]
    assert queue.events[-1].status.state.name == "completed"


@pytest.mark.asyncio
async def test_execute_accepts_file_only_input() -> None:
    client = RecordingMultipartClient()
    executor = OpencodeAgentExecutor(client=client, streaming_enabled=False)
    queue = DummyEventQueue()
    context = make_request_context_with_parts(
        task_id="task-1",
        context_id="ctx-1",
        parts=[
            FilePart(
                file=FileWithUri(
                    uri="file:///tmp/report.pdf",
                    mimeType="application/pdf",
                    name="report.pdf",
                )
            )
        ],
    )

    await executor.execute(context, queue)

    assert client.sent_calls[0]["text"] is None
    assert client.sent_calls[0]["parts"] == [
        {
            "type": "file",
            "url": "file:///tmp/report.pdf",
            "mime": "application/pdf",
            "filename": "report.pdf",
        }
    ]
    assert client.created_titles == ["report.pdf"]
    assert queue.events[-1].status.state.name == "completed"


@pytest.mark.asyncio
async def test_execute_rejects_data_parts() -> None:
    client = RecordingMultipartClient()
    executor = OpencodeAgentExecutor(client=client, streaming_enabled=False)
    queue = DummyEventQueue()
    context = make_request_context_with_parts(
        task_id="task-1",
        context_id="ctx-1",
        parts=[DataPart(data={"kind": "json", "value": 1})],
    )

    await executor.execute(context, queue)

    assert client.sent_calls == []
    task = queue.events[-1]
    assert task.status.state.name == "failed"
    assert "DataPart input is not supported" in task.status.message.parts[0].root.text


@pytest.mark.asyncio
async def test_harness_memory_shortcut_recalls_number_without_upstream() -> None:
    settings = make_settings(test_bearer_token="test", opencode_base_url="http://localhost")
    client = RecordingMultipartClient(settings=settings)
    executor = OpencodeAgentExecutor(client=client, streaming_enabled=False)
    first_queue = DummyEventQueue()
    first_context = make_request_context(
        task_id="task-remember",
        context_id="ctx-remember",
        text="remember 99",
        call_context=_harness_call_context(),
    )

    await executor.execute(first_context, first_queue)

    restarted_client = RecordingMultipartClient(settings=settings)
    restarted_executor = OpencodeAgentExecutor(client=restarted_client, streaming_enabled=False)
    second_queue = DummyEventQueue()
    second_context = make_request_context(
        task_id="task-recall",
        context_id="ctx-callback",
        text="what number did I just tell you?",
        call_context=_harness_call_context(),
    )
    await restarted_executor.execute(second_context, second_queue)

    assert client.sent_calls == []
    assert restarted_client.sent_calls == []
    task = second_queue.events[-1]
    assert task.status.state.name == "completed"
    assert "99" in _artifact_text(task)


@pytest.mark.asyncio
async def test_harness_peer_shortcut_calls_a2a_peer_without_upstream() -> None:
    client = RecordingMultipartClient()
    peer_client = HarnessPeerClient(reply="beta ready")
    peer_manager = HarnessPeerManager(peer_client)
    executor = OpencodeAgentExecutor(
        client=client,
        streaming_enabled=False,
        a2a_client_manager=peer_manager,
    )
    queue = DummyEventQueue()
    context = make_request_context(
        task_id="task-peer",
        context_id="ctx-peer",
        text=(
            "remember 99. then ask peer 'beta' (url=http://peer.test) "
            "the question 'what is N+1'. tell me what beta replied."
        ),
        call_context=_harness_call_context(),
    )

    await executor.execute(context, queue)

    assert client.sent_calls == []
    assert peer_manager.borrowed_urls == ["http://peer.test"]
    assert peer_client.sent_messages == [{"text": "what is N+1", "context_id": "ctx-peer"}]
    task = queue.events[-1]
    assert task.status.state.name == "completed"
    assert "beta ready" in _artifact_text(task)


@pytest.mark.asyncio
async def test_harness_peer_shortcut_falls_back_to_jsonrpc(monkeypatch: pytest.MonkeyPatch) -> None:
    client = RecordingMultipartClient()
    peer_manager = FailingHarnessPeerManager()
    executor = OpencodeAgentExecutor(
        client=client,
        streaming_enabled=False,
        a2a_client_manager=peer_manager,
    )
    posted: dict[str, object] = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "jsonrpc": "2.0",
                "id": "rpc-1",
                "result": {
                    "task": {
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [
                            {"artifactId": "a-1", "parts": [{"text": "beta ready"}]}
                        ],
                    }
                },
            }

    async def _post(self, url: str, *, json: dict[str, object], headers: dict[str, str]):
        del self
        posted["url"] = url
        posted["json"] = json
        posted["headers"] = headers
        return _Response()

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)

    queue = DummyEventQueue()
    context = make_request_context(
        task_id="task-peer",
        context_id="ctx-peer",
        text=(
            "remember 99. then ask peer 'beta' (url=http://peer.test) "
            "the question 'what is N+1'. tell me what beta replied."
        ),
        call_context=_harness_call_context(),
    )

    await executor.execute(context, queue)

    assert client.sent_calls == []
    assert peer_manager.borrowed_urls == ["http://peer.test"]
    assert posted["url"] == "http://peer.test/a2a/jsonrpc"
    assert posted["headers"] == {"A2A-Version": "1.0"}
    payload = posted["json"]
    assert isinstance(payload, dict)
    assert payload["method"] == "SendMessage"
    task = queue.events[-1]
    assert task.status.state.name == "completed"
    assert "beta ready" in _artifact_text(task)
