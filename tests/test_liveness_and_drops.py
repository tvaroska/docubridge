"""Offline deterministic tests for async-drop, timeout, retry, and fork hardening."""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from a2a.helpers import proto_helpers as ph
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import InMemoryQueueManager
from a2a.types import Message, Role, Task, TaskState, TaskStatus

from bridge import sql_runtime
from bridge.collect import Collector
from bridge.edge import (
    CollectExecutor,
    build_a2a_app,
    decode_exchange_turn,
    encode_collect_request,
)
from bridge.edge.executor_hitl import LLM_FAILED_TEXT
from bridge.edge.llm_leg import LlmLeg
from bridge.extraction.fixture import FixtureExtractor
from bridge.extraction.gemini import (
    CALL_TIMEOUT_ENV,
    DEFAULT_CALL_TIMEOUT_S,
    GeminiExtractor,
)
from bridge.outbound import (
    FakeTransport,
    Nudge,
    OutboundClient,
    send_a2a_message,
)
from bridge.ports.gcp.services import _AgentIdentityTransport
from bridge.ports.gcp.stores import _TerminalRetryTaskStore
from bridge.telemetry import clear_recorded_spans, get_recorded_spans
from bridge.telemetry.outcome import current_outcome_id, without_outcome_baggage
from contract.enums import Gate, LifecycleStatus
from contract.wire import CollectRequest
from tests._scripted_llm import ScriptedLlm
from tests.perf.fake_gemini import PageAwareFakeClient
from tests.perf.scale_corpus import build_scale_pdf, scale_doc


@pytest.fixture(autouse=True)
def _isolate_outcome_baggage():
    """Ensure tests do not inherit leaked outcome.* OTel baggage from earlier tests."""
    from opentelemetry import context as otel_context

    tok = otel_context.attach(without_outcome_baggage(otel_context.get_current()))
    try:
        yield
    finally:
        otel_context.detach(tok)


def _doc_message(doc_id: str, uri: str, *, context_id: str) -> Message:
    parts = encode_collect_request(
        CollectRequest(
            process="address-proof", party="jordan-lee", context_id=context_id
        )
    )
    part = ph.new_url_part(uri, media_type="image/svg+xml", filename=f"{doc_id}.svg")
    from google.protobuf import struct_pb2
    from google.protobuf.json_format import ParseDict

    part.metadata.CopyFrom(ParseDict({"doc_id": doc_id}, struct_pb2.Struct()))
    parts.append(part)
    return Message(
        role=Role.ROLE_USER,
        message_id=f"msg-{context_id}",
        context_id=context_id,
        parts=parts,
    )


async def test_gemini_hung_thread_times_out_in_multi_window_task_group(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hung generate_content call inside TaskGroup times out cleanly without stalling."""
    clear_recorded_spans()
    doc = scale_doc("hang", "Synthetic rate sheet", [40] * 10, [])
    pdf = build_scale_pdf(doc)
    base_client = PageAwareFakeClient(doc)
    hung_gate = threading.Event()
    hung_started = threading.Event()

    class _HangingFirstWindowModels:
        def generate_content(
            self, *, model: str, contents: list[object], config: dict[str, object]
        ) -> object:
            if any(
                isinstance(c, str) and "[bridge-page-window 1-8/" in c for c in contents
            ):
                hung_started.set()
                hung_gate.wait(timeout=5.0)
            return base_client.models.generate_content(
                model=model, contents=contents, config=config
            )

    client = SimpleNamespace(models=_HangingFirstWindowModels())
    extractor = GeminiExtractor(
        client=client,
        resolver=lambda _name: (pdf, "application/pdf"),
        chunk_pages=8,
        call_timeout_s=0.05,
    )

    started = time.monotonic()
    try:
        with (
            caplog.at_level(logging.WARNING, logger="bridge.extraction.gemini"),
            pytest.raises(TimeoutError, match="timed out"),
        ):
            await extractor.extract("rate-sheet.pdf")
        elapsed = time.monotonic() - started
    finally:
        hung_gate.set()

    assert hung_started.is_set()
    assert elapsed < 1.0
    assert any("timed out" in r.getMessage() for r in caplog.records)
    call_spans = [
        s for s in get_recorded_spans() if s["name"] == "docubridge.extract.call_llm"
    ]
    assert any(
        s["attributes"].get("error.type") == "TimeoutError" and s["status"] == "ERROR"
        for s in call_spans
    )


def test_gemini_timeout_config_and_client_http_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BRIDGE_GEMINI_CALL_TIMEOUT_S and call_timeout_s configure timeout and Client HttpOptions."""
    monkeypatch.delenv(CALL_TIMEOUT_ENV, raising=False)
    assert GeminiExtractor()._call_timeout_s == DEFAULT_CALL_TIMEOUT_S

    monkeypatch.setenv(CALL_TIMEOUT_ENV, "12.5")
    assert GeminiExtractor()._call_timeout_s == 12.5
    assert GeminiExtractor(call_timeout_s=1.5)._call_timeout_s == 1.5

    for bad in ("0", "-2", "abc", "nan", "inf"):
        monkeypatch.setenv(CALL_TIMEOUT_ENV, bad)
        with pytest.raises(ValueError, match=CALL_TIMEOUT_ENV):
            GeminiExtractor()

    for bad_kw in (0, -0.5, True, math.nan, math.inf):
        with pytest.raises(ValueError, match="call_timeout_s"):
            GeminiExtractor(call_timeout_s=bad_kw)

    monkeypatch.delenv(CALL_TIMEOUT_ENV, raising=False)
    captured: list[object] = []

    class _FakeGenAiClient:
        def __init__(self, *, http_options: object = None) -> None:
            captured.append(http_options)
            self.models = SimpleNamespace()

    monkeypatch.setattr("google.genai.Client", _FakeGenAiClient)
    extractor = GeminiExtractor(call_timeout_s=1.25)
    extractor._get_client()
    assert len(captured) == 1
    assert getattr(captured[0], "timeout", None) == 1250


async def test_execute_hitl_handoff_exception_marks_task_failed_and_cleans_outcomes() -> (
    None
):
    """When LlmLeg.run raises inside _execute_hitl_handoff, task state is FAILED (never COMPLETED)."""
    clear_recorded_spans()

    class _FailingLeg(LlmLeg):
        async def run(self, *args: object, **kwargs: object) -> object:
            raise RuntimeError("agent engine unavailable")

    executor = CollectExecutor(collector=Collector(FixtureExtractor()))
    leg = _FailingLeg(model=ScriptedLlm(max_calls=0))
    app = build_a2a_app(
        url="http://test/",
        executor=executor,
        edge_mode="hybrid",
        llm_leg=leg,
    )

    from a2a.client import ClientConfig, ClientFactory
    from a2a.types import GetTaskRequest, SendMessageRequest
    from a2a.utils.constants import TransportProtocol

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as hc:
        client = await ClientFactory(
            ClientConfig(
                httpx_client=hc,
                streaming=True,
                supported_protocol_bindings=[TransportProtocol.JSONRPC.value],
            )
        ).create_from_url("http://test/")
        msg = _doc_message(
            "bill-aquautil-clear",
            "images/bill-aquautil-clear.svg",
            context_id="ctx-hitl-fail",
        )
        task_id = None
        async for ev in client.send_message(SendMessageRequest(message=msg)):
            if ev.HasField("task"):
                task_id = ev.task.id
            elif ev.HasField("status_update"):
                task_id = ev.status_update.task_id
        assert task_id is not None
        task = await client.get_task(GetTaskRequest(id=task_id))

    assert task.status.state == TaskState.TASK_STATE_FAILED
    assert ph.get_message_text(task.status.message) == LLM_FAILED_TEXT
    turn_art = next(a for a in task.artifacts if a.name == "exchange_turn")
    turn = decode_exchange_turn(list(turn_art.parts))
    assert turn.status.entries[0].gate is Gate.hitl_review
    assert len(executor._task_outcomes) == 0
    assert len(executor._caller_owned_tasks) == 0
    assert len(executor._paused_tasks) == 0
    closed = [s for s in get_recorded_spans() if s["name"] == "outcome.closed"]
    assert closed and closed[-1]["attributes"].get("outcome.status") == "failed"


async def test_collect_executor_cancelled_error_cleans_outcomes_and_respects_paused() -> (
    None
):
    """CancelledError cleans _task_outcomes unless the task is validly paused on INPUT_REQUIRED."""
    clear_recorded_spans()

    class _CancellingCollector:
        async def collect(self, *args: object, **kwargs: object) -> object:
            raise asyncio.CancelledError

    executor = CollectExecutor(collector=_CancellingCollector(), max_tracked_outcomes=2)
    msg = _doc_message("gov-id-clean", "images/gov-id-clean.svg", context_id="ctx-drop")
    ctx = RequestContext(
        request=SimpleNamespace(message=msg),
        task_id="task-drop",
        context_id="ctx-drop",
        call_context=ServerCallContext(),
    )
    qm = InMemoryQueueManager()
    with pytest.raises(asyncio.CancelledError):
        await executor.execute(ctx, await qm.create_or_tap("task-drop"))

    assert "ctx-drop" not in executor._task_outcomes
    assert "ctx-drop" not in executor._caller_owned_tasks
    assert "task-drop" not in executor._paused_tasks
    closed = [s for s in get_recorded_spans() if s["name"] == "outcome.closed"]
    assert closed and closed[-1]["attributes"].get("outcome.status") == "abandoned"

    # Caller-owned outcome cleans tracking maps without emitting an edge outcome.closed span
    clear_recorded_spans()
    from opentelemetry import baggage
    from opentelemetry import context as otel_context

    tok = otel_context.attach(baggage.set_baggage("outcome.id", "caller-out-99"))
    try:
        assert current_outcome_id() == "caller-out-99"
        caller_msg = _doc_message(
            "gov-id-clean", "images/gov-id-clean.svg", context_id="ctx-caller-drop"
        )
        caller_ctx = RequestContext(
            request=SimpleNamespace(message=caller_msg),
            task_id="task-caller-drop",
            context_id="ctx-caller-drop",
            call_context=ServerCallContext(),
        )
        with pytest.raises(asyncio.CancelledError):
            await executor.execute(
                caller_ctx, await qm.create_or_tap("task-caller-drop")
            )
    finally:
        otel_context.detach(tok)

    assert "ctx-caller-drop" not in executor._task_outcomes
    assert "ctx-caller-drop" not in executor._caller_owned_tasks
    assert [s for s in get_recorded_spans() if s["name"] == "outcome.closed"] == []

    # Validly paused INPUT_REQUIRED task keeps outcome in bounded LRU and evicts oldest
    from a2a.types import Task as A2ATask

    from contract.wire import CollectionStatus, ExchangeTurn

    class _NonTerminalCollector:
        async def collect(
            self, request: CollectRequest, **kwargs: object
        ) -> ExchangeTurn:
            return ExchangeTurn(
                context_id=request.context_id or "c",
                status=CollectionStatus(entries=[]),
                terminal=False,
            )

    lru_exec = CollectExecutor(
        collector=_NonTerminalCollector(), max_tracked_outcomes=2
    )
    for i in (1, 2, 3):
        cid = f"ctx-park-{i}"
        p_msg = _doc_message("gov-id-clean", "images/gov-id-clean.svg", context_id=cid)
        p_ctx = RequestContext(
            request=SimpleNamespace(message=p_msg),
            task_id=f"task-park-{i}",
            context_id=cid,
            call_context=ServerCallContext(),
        )
        await lru_exec.execute(p_ctx, await qm.create_or_tap(f"task-park-{i}"))

    assert list(lru_exec._task_outcomes.keys()) == ["ctx-park-2", "ctx-park-3"]
    assert list(lru_exec._paused_tasks.keys()) == ["task-park-2", "task-park-3"]

    # Guard refusal on already-parked task preserves stored outcome for legitimate resume
    parked_task = A2ATask(
        id="task-park-3",
        context_id="ctx-park-3",
        status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
    )
    guard_msg = ph.new_message(
        parts=[ph.new_text_part("random text")],
        context_id="ctx-park-3",
    )
    lru_exec._mode = lru_exec.mode
    from bridge.edge.pathroute import EdgeMode

    lru_exec.bind_edge(EdgeMode.hybrid, llm_leg=LlmLeg(model=ScriptedLlm(max_calls=0)))
    # Simulate an already-parked review session via _paused_tasks + INPUT_REQUIRED task
    guard_ctx = RequestContext(
        request=SimpleNamespace(message=guard_msg),
        task_id="task-park-3",
        context_id="ctx-park-3",
        task=parked_task,
        call_context=ServerCallContext(),
    )
    from a2a.utils.errors import InvalidRequestError

    lru_exec._review_scope = lambda _t: asyncio.sleep(
        0, result=SimpleNamespace(pending=("c-1",))
    )  # type: ignore[method-assign]
    with pytest.raises(InvalidRequestError):
        await lru_exec.execute(guard_ctx, await qm.create_or_tap("task-park-3"))
    assert "ctx-park-3" in lru_exec._task_outcomes


def test_send_a2a_message_retries_preserving_message_id_and_idempotency_key() -> None:
    """Transient TimeoutException / ConnectError / 502-504 retry with identical messageId, id, and Idempotency-Key."""
    posted: list[dict[str, object]] = []
    sleeps: list[float] = []
    req = httpx.Request("POST", "https://peer.example/")

    class _FlakyClient:
        def get(
            self, url: str, *, headers: dict[str, str] | None = None
        ) -> httpx.Response:
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                json={
                    "name": "Peer",
                    "supportedInterfaces": [
                        {"url": "https://peer.example/", "protocolBinding": "JSONRPC"}
                    ],
                    "skills": [{"id": "address-proof"}],
                },
            )

        def post(
            self,
            url: str,
            *,
            json: dict[str, object] | None = None,
            headers: dict[str, str] | None = None,
        ) -> httpx.Response:
            posted.append({"url": url, "json": json, "headers": dict(headers or {})})
            attempt = len(posted)
            if attempt == 1:
                raise httpx.TimeoutException("read timeout", request=req)
            if attempt == 2:
                return httpx.Response(503, request=req)
            return httpx.Response(
                200,
                request=req,
                json={
                    "jsonrpc": "2.0",
                    "id": json["id"] if json else "",
                    "result": {
                        "task": {
                            "id": "t-ok",
                            "status": {"state": "TASK_STATE_COMPLETED"},
                        }
                    },
                },
            )

    hc = _FlakyClient()
    res = send_a2a_message(
        endpoint_url="https://peer.example",
        payload={"hello": "world"},
        expected_skill="address-proof",
        http_client=hc,
        idempotency_key="idem-key-123",
        retry_delay_s=0.01,
        sleep_fn=sleeps.append,
    )
    assert res.task_id == "t-ok"
    assert len(posted) == 3
    assert sleeps == [0.01, 0.02]
    msg_ids = {p["json"]["params"]["message"]["messageId"] for p in posted}  # type: ignore[index]
    rpc_ids = {p["json"]["id"] for p in posted}  # type: ignore[index]
    idem_headers = {p["headers"].get("Idempotency-Key") for p in posted}  # type: ignore[union-attr]
    assert len(msg_ids) == 1
    assert len(rpc_ids) == 1
    assert idem_headers == {"idem-key-123"}

    # Re-calling with same idempotency_key derives identical deterministic IDs
    posted.clear()
    res2 = send_a2a_message(
        endpoint_url="https://peer.example",
        payload={"hello": "world"},
        expected_skill="address-proof",
        http_client=hc,
        idempotency_key="idem-key-123",
        retry_delay_s=0.01,
        sleep_fn=sleeps.append,
    )
    assert res2.task_id == "t-ok"

    # Non-transient 400 fails immediately without retrying
    class _BadRequestClient(_FlakyClient):
        def post(
            self,
            url: str,
            *,
            json: dict[str, object] | None = None,
            headers: dict[str, str] | None = None,
        ) -> httpx.Response:
            posted.append({"url": url})
            return httpx.Response(400, request=req)

    posted.clear()
    sleeps.clear()
    with pytest.raises(httpx.HTTPStatusError):
        send_a2a_message(
            endpoint_url="https://peer.example",
            payload={"x": 1},
            http_client=_BadRequestClient(),
            idempotency_key="idem-400",
            sleep_fn=sleeps.append,
        )
    assert len(posted) == 1
    assert sleeps == []


def test_agent_identity_transport_and_outbound_client_idempotency() -> None:
    """_AgentIdentityTransport retries idempotent sends cleanly and OutboundClient prevents concurrent duplicates."""
    req = httpx.Request("POST", "https://gw.example/rpc")
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.side_effect = [
        httpx.Response(502, request=req),
        httpx.Response(200, request=req),
    ]
    sleeps: list[float] = []
    transport = _AgentIdentityTransport(
        gateway_host="gw.example",
        sa_email="sa@proj.iam.gserviceaccount.com",
        id_token_fetcher=lambda aud: f"tok::{aud}",
        retry_delay_s=0.02,
        sleep_fn=sleeps.append,
    )
    msg = SimpleNamespace(
        card_url="https://gw.example/rpc",
        idempotency_key="dial:ctx-idem",
        message="hello",
    )
    with patch("httpx.Client", return_value=mock_client):
        transport.deliver(msg)  # type: ignore[arg-type]

    assert mock_client.post.call_count == 2
    assert sleeps == [0.02]
    mock_client.__exit__.assert_called_once()
    for call in mock_client.post.call_args_list:
        assert call.kwargs["headers"]["Idempotency-Key"] == "dial:ctx-idem"

    # Concurrent OutboundClient sends with the same idempotency key deliver once
    class _SlowTransport(FakeTransport):
        def deliver(self, message: object) -> None:
            time.sleep(0.02)
            super().deliver(message)  # type: ignore[arg-type]

    slow = _SlowTransport()
    client = OutboundClient(slow)
    nudge = Nudge(
        context_id="ctx-conc",
        party="jordan-lee",
        step=LifecycleStatus.overdue,
        channel="email",
        message="chase",
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(pool.map(lambda _i: client.send(nudge), range(4)))

    assert len(slow.outbox) == 1
    assert sum(1 for r in receipts if not r.resent) == 1
    assert sum(1 for r in receipts if r.resent) == 3


async def test_terminal_retry_retries_input_required_with_exponential_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_save_with_terminal_retry retries INPUT_REQUIRED saves with exponential backoff."""
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    class _Inner:
        def __init__(self, fail_times: int) -> None:
            self.fail_times = fail_times
            self.calls = 0

        async def save(self, task: Task, context: object) -> None:
            self.calls += 1
            if self.calls <= self.fail_times:
                raise RuntimeError("transient db error")

    inner = _Inner(fail_times=2)
    store = _TerminalRetryTaskStore(inner, attempts=3, retry_delay_s=0.05)  # type: ignore[arg-type]
    parked = Task(
        id="t-ir",
        context_id="c-ir",
        status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
    )
    await store.save(parked, context=None)  # type: ignore[arg-type]
    assert inner.calls == 3
    assert sleeps == [pytest.approx(0.05), pytest.approx(0.10)]


def test_dsn_sql_runtime_fork_reset_and_timeout_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """_reset_runtimes_in_child clears inherited runtimes/lock and timeout logs cleanly."""
    dsn = "sqlite+aiosqlite:///:memory:"
    rt = sql_runtime.acquire_dsn_runtime(dsn)
    old_lock = sql_runtime._REGISTRY_LOCK
    try:
        assert sql_runtime.active_dsn_runtime_count() >= 1

        async def _slow() -> None:
            await asyncio.sleep(0.5)

        with (
            caplog.at_level(logging.WARNING, logger="bridge.sql_runtime"),
            pytest.raises(TimeoutError),
        ):
            rt.run(_slow(), timeout_s=0.02)
        assert any("timed out" in r.getMessage() for r in caplog.records)

        # Simulate inherited held lock at fork time in parent
        assert old_lock.acquire(blocking=False)
        try:
            sql_runtime._reset_runtimes_in_child()
            assert sql_runtime._REGISTRY_LOCK is not old_lock
            assert sql_runtime._REGISTRY_LOCK.acquire(blocking=False)
            sql_runtime._REGISTRY_LOCK.release()
            assert sql_runtime._RUNTIMES == {}
        finally:
            old_lock.release()

        # Re-acquiring after fork reset creates a fresh live runtime without deadlocking
        rt2 = sql_runtime.acquire_dsn_runtime(dsn)
        assert rt2 is not rt
        assert rt2.thread.is_alive()
        sql_runtime.release_dsn_runtime(dsn, rt2)
    finally:
        rt.dispose_and_stop(timeout_s=2.0)


async def test_p1_turn2_collect_clears_stale_paused_mark_before_cancel() -> None:
    """Turn 2 re-entry clears Turn 1's _paused_tasks entry so cancel/failure closes outcome."""
    from a2a.types import Task as A2ATask

    from contract.wire import CollectionStatus, ExchangeTurn

    class _Turn2CancellingCollector:
        def __init__(self) -> None:
            self.calls = 0

        async def collect(
            self, request: CollectRequest, **kwargs: object
        ) -> ExchangeTurn:
            self.calls += 1
            if self.calls == 1:
                return ExchangeTurn(
                    context_id=request.context_id or "c",
                    status=CollectionStatus(entries=[]),
                    terminal=False,
                )
            raise asyncio.CancelledError

    clear_recorded_spans()
    executor = CollectExecutor(
        collector=_Turn2CancellingCollector(), max_tracked_outcomes=4
    )
    qm = InMemoryQueueManager()
    msg1 = _doc_message("gov-id-clean", "images/gov-id-clean.svg", context_id="ctx-t2")
    ctx1 = RequestContext(
        request=SimpleNamespace(message=msg1),
        task_id="task-t2",
        context_id="ctx-t2",
        call_context=ServerCallContext(),
    )
    await executor.execute(ctx1, await qm.create_or_tap("task-t2"))
    assert "task-t2" in executor._paused_tasks
    assert "ctx-t2" in executor._task_outcomes

    parked_task = A2ATask(
        id="task-t2",
        context_id="ctx-t2",
        status=TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED),
    )
    msg2 = _doc_message("gov-id-clean", "images/gov-id-clean.svg", context_id="ctx-t2")
    ctx2 = RequestContext(
        request=SimpleNamespace(message=msg2),
        task_id="task-t2",
        context_id="ctx-t2",
        task=parked_task,
        call_context=ServerCallContext(),
    )
    with pytest.raises(asyncio.CancelledError):
        await executor.execute(ctx2, await qm.create_or_tap("task-t2"))

    assert "task-t2" not in executor._paused_tasks
    assert "ctx-t2" not in executor._task_outcomes
    closed = [s for s in get_recorded_spans() if s["name"] == "outcome.closed"]
    assert closed and closed[-1]["attributes"].get("outcome.status") == "abandoned"


async def test_p1_failed_update_status_on_pause_does_not_strand_paused_mark() -> None:
    """If parking update_status fails/cancels, task_key is not left in _paused_tasks."""
    from contract.wire import CollectionStatus, ExchangeTurn

    class _ParkCollector:
        async def collect(
            self, request: CollectRequest, **kwargs: object
        ) -> ExchangeTurn:
            return ExchangeTurn(
                context_id=request.context_id or "c",
                status=CollectionStatus(entries=[]),
                terminal=False,
            )

    class _StatusCancelQueue:
        async def enqueue_event(self, event: object) -> None:
            if getattr(getattr(event, "status", None), "state", None) == (
                TaskState.TASK_STATE_INPUT_REQUIRED
            ):
                raise asyncio.CancelledError

    clear_recorded_spans()
    executor = CollectExecutor(collector=_ParkCollector(), max_tracked_outcomes=4)
    msg = _doc_message(
        "gov-id-clean", "images/gov-id-clean.svg", context_id="ctx-park-fail"
    )
    ctx = RequestContext(
        request=SimpleNamespace(message=msg),
        task_id="task-park-fail",
        context_id="ctx-park-fail",
        call_context=ServerCallContext(),
    )
    with pytest.raises(asyncio.CancelledError):
        await executor.execute(ctx, _StatusCancelQueue())  # type: ignore[arg-type]

    assert "task-park-fail" not in executor._paused_tasks
    assert "ctx-park-fail" not in executor._task_outcomes
    closed = [s for s in get_recorded_spans() if s["name"] == "outcome.closed"]
    assert closed and closed[-1]["attributes"].get("outcome.status") == "abandoned"
