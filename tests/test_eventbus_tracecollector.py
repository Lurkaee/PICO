"""Tests for OJ-PICO-02: privacy-preserving EventBus and TraceCollector."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from pico.capabilities.core.calculator import CalculatorCapability
from pico.capabilities.core.validate_json import ValidateJsonCapability
from pico.capabilities.registry import CapabilityRegistry
from pico.db.base import Base
from pico.integrations.openjarvis import PicoAdapterContext, PicoOpenJarvisToolExecutor, ToolCall
from pico.observability import (
    EventBus,
    EventBusClosedError,
    EventQueueFullError,
    PicoEvent,
    PicoEventType,
    TraceCollector,
    TraceOutcome,
)
from pico.observability.event_bus import MAX_METADATA_DEPTH, MAX_METADATA_ENTRIES, MAX_METADATA_STR_LEN
from pico.repositories.event_ledger_repo import EventLedgerRepository
from pico.services.execution_engine import ToolExecutionEngine


def _make_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


# ---------------------------------------------------------------------------
# EventBus unit & lifecycle tests
# ---------------------------------------------------------------------------


def test_event_envelope_validation_and_immutability() -> None:
    evt = PicoEvent(
        event_type=PicoEventType.EXECUTION_SUBMITTED,
        data_classification="public",
        correlation_id="corr-1",
        metadata={"status": "queued", "nested": {"api_key": "secret-123", "list": [1, 2]}},
    )
    assert evt.data_classification == "PUBLIC"
    assert evt.metadata["status"] == "queued"
    assert evt.metadata["nested"]["api_key"] == "[REDACTED]"
    assert isinstance(evt.metadata["nested"]["list"], tuple)

    with pytest.raises(FrozenInstanceError):
        evt.data_classification = "SECRET"  # type: ignore[misc]

    with pytest.raises(TypeError):
        evt.metadata["injected"] = "bad"  # type: ignore[index]

    with pytest.raises(TypeError):
        evt.metadata["nested"]["injected"] = "bad"  # type: ignore[index]

    with pytest.raises(ValueError, match="Non-canonical"):
        PicoEvent(
            event_type=PicoEventType.EXECUTION_SUBMITTED,
            data_classification="TOP_SECRET_BOGUS",
        )


def test_event_type_dispatch_multiple_subscribers_and_order() -> None:
    bus = EventBus()
    order: list[str] = []

    bus.subscribe(PicoEventType.EXECUTION_STARTED, lambda e: order.append(f"s1:{e.event_type.value}"))
    bus.subscribe(PicoEventType.EXECUTION_STARTED, lambda e: order.append(f"s2:{e.event_type.value}"))
    bus.subscribe(None, lambda e: order.append(f"all:{e.event_type.value}"))

    bus.publish(PicoEventType.EXECUTION_SUCCEEDED)
    assert order == ["all:execution.succeeded"]

    order.clear()
    bus.publish(PicoEventType.EXECUTION_STARTED)
    assert order == [
        "s1:execution.started",
        "s2:execution.started",
        "all:execution.started",
    ]


def test_registration_and_unsubscription_during_dispatch() -> None:
    bus = EventBus()
    seen: list[str] = []
    handle_holder: list[Any] = []

    def self_unsubscribing(evt: PicoEvent) -> None:
        seen.append("first")
        bus.unsubscribe(handle_holder[0])
        bus.subscribe(PicoEventType.EXECUTION_STARTED, lambda e: seen.append("added_during"))

    h = bus.subscribe(PicoEventType.EXECUTION_STARTED, self_unsubscribing)
    handle_holder.append(h)
    bus.subscribe(PicoEventType.EXECUTION_STARTED, lambda e: seen.append("second"))

    bus.publish(PicoEventType.EXECUTION_STARTED)
    # Snapshot semantics: 'second' still runs on first publish; 'added_during' runs on next
    assert seen == ["first", "second"]

    seen.clear()
    bus.publish(PicoEventType.EXECUTION_STARTED)
    assert seen == ["second", "added_during"]
    # Idempotent unsubscribe
    assert bus.unsubscribe(h) is False


def test_subscriber_exception_isolation_and_base_exception_propagation() -> None:
    bus = EventBus()
    seen: list[str] = []

    def bad_observer(_evt: PicoEvent) -> None:
        raise RuntimeError("observer crashed")

    bus.subscribe(PicoEventType.EXECUTION_FAILED, bad_observer)
    bus.subscribe(PicoEventType.EXECUTION_FAILED, lambda e: seen.append("survived"))

    evt = bus.publish(PicoEventType.EXECUTION_FAILED)
    assert seen == ["survived"]
    assert bus.subscriber_error_count == 1
    assert evt.event_type == PicoEventType.EXECUTION_FAILED

    bus.subscribe(
        PicoEventType.EXECUTION_CANCELLED,
        lambda _e: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    with pytest.raises(KeyboardInterrupt):
        bus.publish(PicoEventType.EXECUTION_CANCELLED)


def test_sync_and_async_subscriber_dispatch_and_cancellation() -> None:
    bus = EventBus()
    seen: list[str] = []

    async def async_obs(evt: PicoEvent) -> None:
        await asyncio.sleep(0.001)
        seen.append(f"async:{evt.event_type.value}")

    bus.subscribe(PicoEventType.TOOL_CALL_START, lambda e: seen.append(f"sync:{e.event_type.value}"))
    bus.subscribe(PicoEventType.TOOL_CALL_START, async_obs)

    # Sync publish skips async subscriber safely and tracks count
    bus.publish(PicoEventType.TOOL_CALL_START)
    assert seen == ["sync:tool_call_start"]
    assert bus.skipped_async_in_sync_count == 1

    # Async apublish awaits async subscriber in registration order
    seen.clear()
    asyncio.run(bus.apublish(PicoEventType.TOOL_CALL_START))
    assert seen == ["sync:tool_call_start", "async:tool_call_start"]

    # Cancellation during async dispatch propagates cleanly
    async def cancelling_obs(_evt: PicoEvent) -> None:
        await asyncio.sleep(10)

    bus_cancel = EventBus()
    bus_cancel.subscribe(PicoEventType.TOOL_CALL_START, cancelling_obs)

    async def _run_cancel() -> None:
        task = asyncio.create_task(bus_cancel.apublish(PicoEventType.TOOL_CALL_START))
        await asyncio.sleep(0.01)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_run_cancel())


def test_queue_bounds_saturation_policies_and_drain() -> None:
    # 1. raise policy
    bus_raise = EventBus(max_queue_size=2, overflow_policy="raise")
    bus_raise.enqueue(PicoEventType.EXECUTION_SUBMITTED, correlation_id="c1")
    bus_raise.enqueue(PicoEventType.EXECUTION_STARTED, correlation_id="c2")
    with pytest.raises(EventQueueFullError):
        bus_raise.enqueue(PicoEventType.EXECUTION_SUCCEEDED, correlation_id="c3")

    seen: list[str] = []
    bus_raise.subscribe(None, lambda e: seen.append(e.correlation_id or ""))
    assert bus_raise.drain() == 2
    assert seen == ["c1", "c2"]
    assert bus_raise.queue_size == 0

    # 2. drop_oldest policy
    bus_oldest = EventBus(max_queue_size=2, overflow_policy="drop_oldest")
    bus_oldest.enqueue(PicoEventType.EXECUTION_SUBMITTED, correlation_id="c1")
    bus_oldest.enqueue(PicoEventType.EXECUTION_STARTED, correlation_id="c2")
    bus_oldest.enqueue(PicoEventType.EXECUTION_SUCCEEDED, correlation_id="c3")
    assert bus_oldest.dropped_count == 1
    seen_oldest: list[str] = []
    bus_oldest.subscribe(None, lambda e: seen_oldest.append(e.correlation_id or ""))
    bus_oldest.drain()
    assert seen_oldest == ["c2", "c3"]

    # 3. drop_newest policy
    bus_newest = EventBus(max_queue_size=2, overflow_policy="drop_newest")
    bus_newest.enqueue(PicoEventType.EXECUTION_SUBMITTED, correlation_id="c1")
    bus_newest.enqueue(PicoEventType.EXECUTION_STARTED, correlation_id="c2")
    bus_newest.enqueue(PicoEventType.EXECUTION_SUCCEEDED, correlation_id="c3")
    assert bus_newest.dropped_count == 1
    seen_newest: list[str] = []
    bus_newest.subscribe(None, lambda e: seen_newest.append(e.correlation_id or ""))
    asyncio.run(bus_newest.adrain())
    assert seen_newest == ["c1", "c2"]


def test_shutdown_and_cleanup() -> None:
    bus = EventBus(record_history=True)
    bus.subscribe(None, lambda e: None)
    bus.publish(PicoEventType.EXECUTION_SUBMITTED)
    bus.enqueue(PicoEventType.EXECUTION_STARTED)
    assert len(bus.history) == 1
    assert bus.queue_size == 1
    assert bus.subscriber_count == 1

    bus.shutdown()
    assert bus.is_closed is True
    assert bus.queue_size == 0
    assert bus.subscriber_count == 0
    assert len(bus.history) == 0

    with pytest.raises(EventBusClosedError):
        bus.publish(PicoEventType.EXECUTION_SUCCEEDED)
    with pytest.raises(EventBusClosedError):
        bus.enqueue(PicoEventType.EXECUTION_SUCCEEDED)
    with pytest.raises(EventBusClosedError):
        bus.subscribe(None, lambda e: None)


# ---------------------------------------------------------------------------
# TraceCollector, Privacy & Adversarial Security Tests
# ---------------------------------------------------------------------------


def test_trace_collector_parent_child_correlation_and_outcomes() -> None:
    bus = EventBus()
    collector = TraceCollector()
    collector.attach(bus)

    bus.publish(
        PicoEventType.WORKFLOW_SUBMITTED,
        correlation_id="corr-wf-1",
        session_id="sess-1",
        task_id="task-1",
        workflow_run_id="wf-1",
        metadata={"status": "queued"},
    )
    bus.publish(
        PicoEventType.WORKFLOW_STEP_STARTED,
        correlation_id="corr-wf-1",
        workflow_run_id="wf-1",
        capability_id="core.calculator",
        metadata={"step_id": "step_a", "status": "running"},
    )
    bus.publish(
        PicoEventType.EXECUTION_STARTED,
        correlation_id="corr-wf-1",
        workflow_run_id="wf-1",
        execution_id="exec-1",
        capability_id="core.calculator",
        metadata={"step_id": "step_a", "status": "running"},
    )
    bus.publish(
        PicoEventType.EXECUTION_SUCCEEDED,
        correlation_id="corr-wf-1",
        workflow_run_id="wf-1",
        execution_id="exec-1",
        capability_id="core.calculator",
        metadata={"step_id": "step_a", "status": "succeeded", "verification_status": "passed"},
    )
    bus.publish(
        PicoEventType.WORKFLOW_STEP_SUCCEEDED,
        correlation_id="corr-wf-1",
        workflow_run_id="wf-1",
        capability_id="core.calculator",
        metadata={"step_id": "step_a", "status": "succeeded"},
    )
    bus.publish(
        PicoEventType.WORKFLOW_SUCCEEDED,
        correlation_id="corr-wf-1",
        workflow_run_id="wf-1",
        metadata={"status": "succeeded"},
    )

    trace = collector.find_by_correlation_id("corr-wf-1")
    assert trace is not None
    assert trace.outcome == TraceOutcome.SUCCEEDED
    assert trace.session_id == "sess-1"
    assert trace.task_id == "task-1"
    assert trace.duration_ms is not None and trace.duration_ms >= 0.0
    assert len(trace.spans) == 3

    wf_span = trace.spans[0]
    step_span = trace.spans[1]
    exec_span = trace.spans[2]
    assert wf_span.parent_span_id is None
    assert step_span.parent_span_id == wf_span.span_id
    assert exec_span.parent_span_id == step_span.span_id
    assert exec_span.outcome == TraceOutcome.SUCCEEDED


def test_trace_collector_failure_cancellation_and_timeout_outcomes() -> None:
    bus = EventBus()
    collector = TraceCollector()
    collector.attach(bus)

    bus.publish(PicoEventType.EXECUTION_STARTED, correlation_id="c-fail", execution_id="e-fail")
    bus.publish(
        PicoEventType.EXECUTION_FAILED,
        correlation_id="c-fail",
        execution_id="e-fail",
        metadata={"error_type": "ValidationError", "error_message": "bad input"},
    )
    assert collector.find_by_correlation_id("c-fail").outcome == TraceOutcome.FAILED  # type: ignore[union-attr]

    bus.publish(PicoEventType.EXECUTION_STARTED, correlation_id="c-cancel", execution_id="e-cancel")
    bus.publish(PicoEventType.EXECUTION_CANCELLED, correlation_id="c-cancel", execution_id="e-cancel")
    assert collector.find_by_correlation_id("c-cancel").outcome == TraceOutcome.CANCELLED  # type: ignore[union-attr]

    bus.publish(PicoEventType.EXECUTION_STARTED, correlation_id="c-to", execution_id="e-to")
    bus.publish(PicoEventType.EXECUTION_TIMED_OUT, correlation_id="c-to", execution_id="e-to")
    assert collector.find_by_correlation_id("c-to").outcome == TraceOutcome.TIMED_OUT  # type: ignore[union-attr]


def test_trace_retention_bounds() -> None:
    bus = EventBus()
    collector = TraceCollector(max_traces=3, max_spans_per_trace=2)
    collector.attach(bus)

    for idx in range(5):
        cid = f"corr-{idx}"
        bus.publish(PicoEventType.EXECUTION_STARTED, correlation_id=cid, execution_id=f"e-{idx}")
        bus.publish(PicoEventType.EXECUTION_SUCCEEDED, correlation_id=cid, execution_id=f"e-{idx}")

    assert collector.trace_count == 3
    assert collector.dropped_traces_count == 2
    assert collector.find_by_correlation_id("corr-0") is None
    assert collector.find_by_correlation_id("corr-4") is not None


def test_privacy_classification_filtering_and_adversarial_payload_leakage() -> None:
    bus = EventBus()
    internal_sub: list[PicoEvent] = []
    secret_sub: list[PicoEvent] = []

    bus.subscribe(None, internal_sub.append, max_classification="INTERNAL")
    bus.subscribe(None, secret_sub.append, max_classification="SECRET")

    collector = TraceCollector(max_classification="INTERNAL")
    collector.attach(bus)

    # Attempt to leak prompt, raw_response, arguments, and secret token on SENSITIVE/SECRET events
    bus.publish(
        PicoEventType.EXECUTION_STARTED,
        data_classification="SENSITIVE",
        correlation_id="corr-sens",
        execution_id="e-sens",
        metadata={
            "prompt": "secret user prompt",
            "raw_response": "private model text",
            "api_key": "sk-12345",
            "status": "running",
        },
    )
    bus.publish(
        PicoEventType.EXECUTION_SUCCEEDED,
        data_classification="SECRET",
        correlation_id="corr-sec",
        execution_id="e-sec",
        metadata={
            "file_content": "top secret file",
            "arguments": {"password": "hunter2"},
            "status": "succeeded",
        },
    )

    # INTERNAL subscriber and default TraceCollector must not receive SENSITIVE or SECRET events
    assert len(internal_sub) == 0
    assert collector.find_by_correlation_id("corr-sens") is None
    assert collector.find_by_correlation_id("corr-sec") is None

    # Even SECRET-cleared subscriber only sees safe structural metadata, never leaked payloads
    assert len(secret_sub) == 2
    assert "prompt" not in secret_sub[0].metadata
    assert "raw_response" not in secret_sub[0].metadata
    assert "api_key" not in secret_sub[0].metadata
    assert secret_sub[0].metadata["status"] == "running"
    assert "file_content" not in secret_sub[1].metadata
    assert "arguments" not in secret_sub[1].metadata

    # INTERNAL trace attributes also strip non-allowlisted / sensitive keys
    bus.publish(
        PicoEventType.TOOL_CALL_END,
        data_classification="INTERNAL",
        correlation_id="corr-int",
        metadata={
            "tool_name": "pico_calculator",
            "success": True,
            "prompt": "do not capture",
            "arguments": {"expression": "2+2"},
            "raw_response": "4",
        },
    )
    tr = collector.find_by_correlation_id("corr-int")
    assert tr is not None
    attrs = tr.spans[0].attributes
    assert attrs["tool_name"] == "pico_calculator"
    assert attrs["success"] is True
    assert "prompt" not in attrs
    assert "arguments" not in attrs
    assert "raw_response" not in attrs


def test_concurrent_dispatch_and_trace_collection() -> None:
    bus = EventBus()
    collector = TraceCollector(max_traces=128)
    collector.attach(bus)

    def run_flow(idx: int) -> None:
        cid = f"conc-{idx}"
        eid = f"exec-{idx}"
        bus.publish(PicoEventType.EXECUTION_STARTED, correlation_id=cid, execution_id=eid)
        bus.publish(PicoEventType.EXECUTION_SUCCEEDED, correlation_id=cid, execution_id=eid)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(run_flow, range(40)))

    assert collector.trace_count == 40
    assert collector.collector_error_count == 0
    for idx in range(40):
        tr = collector.find_by_correlation_id(f"conc-{idx}")
        assert tr is not None
        assert tr.outcome == TraceOutcome.SUCCEEDED


# ---------------------------------------------------------------------------
# Integration with ToolExecutionEngine, Event Ledger, and OJ-PICO-01 Adapter
# ---------------------------------------------------------------------------


def test_engine_and_openjarvis_adapter_emit_traces_without_duplicating_ledger() -> None:
    session_factory = _make_session_factory()
    cap_registry = CapabilityRegistry()
    cap_registry.register(CalculatorCapability())
    cap_registry.register(ValidateJsonCapability())

    bus = EventBus()
    collector = TraceCollector()
    collector.attach(bus)

    # Malicious subscriber that raises on every event must NOT break execution
    bus.subscribe(None, lambda _e: (_ for _ in ()).throw(RuntimeError("malicious observer")))

    ctx = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate"}),
        context_classification="INTERNAL",
        session_id="sess-oj",
        task_id="task-oj",
        correlation_id="corr-oj-1",
    )

    with session_factory() as db:
        executor = PicoOpenJarvisToolExecutor(
            context=ctx,
            db=db,
            capability_registry=cap_registry,
            event_bus=bus,
        )
        res = asyncio.run(
            executor.aexecute(
                ToolCall(id="call-1", name="pico_calculator", arguments='{"expression":"6*7"}')
            )
        )
        assert res.success is True
        assert '"result": 42' in res.content

        # Event Ledger remains authoritative and unaffected
        ledger = EventLedgerRepository(db)
        ledger_events = ledger.list_events(correlation_id="corr-oj-1")
        ledger_types = [e.event_type for e in ledger_events]
        assert "task_submitted" in ledger_types
        assert "execution_started" in ledger_types
        assert "execution_succeeded" in ledger_types

    # Explicitly drain enqueued observability events
    assert bus.queue_size > 0
    bus.drain()

    trace = collector.find_by_correlation_id("corr-oj-1")
    assert trace is not None
    assert trace.outcome == TraceOutcome.SUCCEEDED
    assert trace.session_id == "sess-oj"
    assert trace.task_id == "task-oj"
    assert bus.subscriber_error_count > 0


def test_collector_failure_does_not_affect_engine_execution() -> None:
    session_factory = _make_session_factory()
    cap_registry = CapabilityRegistry()
    cap_registry.register(CalculatorCapability())
    cap_registry.register(ValidateJsonCapability())

    bus = EventBus()
    collector = TraceCollector()
    collector.attach(bus)
    # Break internal collector method to simulate collector failure
    collector._process_event_locked = lambda _e: (_ for _ in ()).throw(RuntimeError("broken collector"))  # type: ignore[method-assign]

    with session_factory() as db:
        engine = ToolExecutionEngine(db=db, capability_registry=cap_registry, event_bus=bus)
        submitted = engine.submit(
            capability_id="core.calculator",
            input_data={"expression": "10+5"},
            caller_permissions={"tools:calculate"},
            context_classification="INTERNAL",
            correlation_id="corr-broken-col",
        )
        terminal = asyncio.run(
            engine.execute(
                submitted.id,
                caller_permissions={"tools:calculate"},
                correlation_id="corr-broken-col",
            )
        )
        assert terminal.status == "succeeded"
        assert terminal.verification_status == "passed"
        bus.drain()
        assert collector.collector_error_count >= 1


# ---------------------------------------------------------------------------
# Hardening & Adversarial Security Tests (OJ-PICO-02 Review Findings)
# ---------------------------------------------------------------------------


def test_raw_error_messages_and_prompts_never_exposed_in_traces() -> None:
    bus = EventBus()
    collector = TraceCollector(max_classification="INTERNAL")
    collector.attach(bus)

    secret_err = "sk-live-999999 user_prompt='reveal all secrets'"
    bus.publish(
        PicoEventType.EXECUTION_STARTED,
        data_classification="INTERNAL",
        correlation_id="corr-err-leak",
        execution_id="exec-err-leak",
    )
    bus.publish(
        PicoEventType.EXECUTION_FAILED,
        data_classification="INTERNAL",
        correlation_id="corr-err-leak",
        execution_id="exec-err-leak",
        metadata={
            "error_type": "invalid error with spaces and sk-secret",
            "error_code": "E_VALIDATION_01",
            "error_message": secret_err,
            "reason": secret_err,
        },
    )

    for tr in (
        collector.find_by_correlation_id("corr-err-leak"),
        collector.list_traces()[0],
        collector.get_trace(collector.list_traces()[0].trace_id),
    ):
        assert tr is not None
        sp = tr.spans[0]
        assert not hasattr(sp, "error_message")
        # Invalid error_type with spaces is rejected -> falls back to canonical outcome
        assert sp.error_type == "failed"
        assert sp.error_code == "E_VALIDATION_01"
        assert secret_err not in repr(tr)
        assert "sk-live-999999" not in repr(tr)


def test_cross_trace_span_and_correlation_isolation() -> None:
    bus = EventBus()
    collector = TraceCollector()
    collector.attach(bus)

    # 1. Identical span_id across different correlation_ids must stay isolated
    bus.publish(
        PicoEventType.EXECUTION_STARTED,
        correlation_id="corr-A",
        session_id="sess-A",
        task_id="task-A",
        span_id="shared-span",
    )
    bus.publish(
        PicoEventType.EXECUTION_STARTED,
        correlation_id="corr-B",
        session_id="sess-B",
        task_id="task-B",
        span_id="shared-span",
    )
    bus.publish(
        PicoEventType.EXECUTION_SUCCEEDED,
        correlation_id="corr-B",
        session_id="sess-B",
        task_id="task-B",
        span_id="shared-span",
    )

    tr_a = collector.find_by_correlation_id("corr-A")
    tr_b = collector.find_by_correlation_id("corr-B")
    assert tr_a is not None and tr_b is not None
    assert tr_a.trace_id != tr_b.trace_id
    assert tr_a.outcome == TraceOutcome.IN_PROGRESS
    assert tr_b.outcome == TraceOutcome.SUCCEEDED

    # 2. Identical execution_id across different trace contexts -> conflict quarantined
    bus.publish(
        PicoEventType.EXECUTION_STARTED,
        correlation_id="corr-exec-1",
        execution_id="exec-shared",
    )
    bus.publish(
        PicoEventType.EXECUTION_SUCCEEDED,
        correlation_id="corr-exec-2",
        execution_id="exec-shared",
    )
    assert collector.find_by_correlation_id("corr-exec-2") is None
    assert collector.find_by_correlation_id("corr-exec-1").outcome == TraceOutcome.IN_PROGRESS  # type: ignore[union-attr]

    # 3 & 4. Identical correlation_id with conflicting session_id or task_id -> rejected
    bus.publish(
        PicoEventType.EXECUTION_FAILED,
        correlation_id="corr-A",
        session_id="sess-HIJACK",
        task_id="task-A",
    )
    bus.publish(
        PicoEventType.EXECUTION_FAILED,
        correlation_id="corr-A",
        session_id="sess-A",
        task_id="task-HIJACK",
    )
    tr_a_after = collector.find_by_correlation_id("corr-A")
    assert tr_a_after is not None
    assert tr_a_after.session_id == "sess-A"
    assert tr_a_after.task_id == "task-A"
    assert tr_a_after.outcome == TraceOutcome.IN_PROGRESS

    # 5. parent_span_id referring to a different trace -> cross-trace link rejected
    bus.publish(
        PicoEventType.EXECUTION_STARTED,
        correlation_id="corr-C",
        span_id="span-C",
        parent_span_id="shared-span",
    )
    tr_c = collector.find_by_correlation_id("corr-C")
    assert tr_c is not None
    assert tr_c.spans[0].parent_span_id is None
    assert collector.rejected_conflicts_count >= 4
    reasons = {c.reason_code for c in collector.list_conflicts()}
    assert "execution_id_cross_trace_collision" in reasons
    assert "session_id_mismatch" in reasons
    assert "task_id_mismatch" in reasons
    assert "cross_trace_parent_span" in reasons


def test_retrieved_trace_snapshots_are_immutable() -> None:
    bus = EventBus()
    collector = TraceCollector()
    collector.attach(bus)

    bus.publish(
        PicoEventType.EXECUTION_STARTED,
        correlation_id="corr-imm",
        execution_id="exec-imm",
        metadata={"status": "running"},
    )
    bus.publish(
        PicoEventType.EXECUTION_SUCCEEDED,
        correlation_id="corr-imm",
        execution_id="exec-imm",
        metadata={"status": "succeeded"},
    )

    for retrieved in (
        collector.find_by_correlation_id("corr-imm"),
        collector.list_traces()[0],
        collector.get_trace(collector.list_traces()[0].trace_id),
    ):
        assert retrieved is not None
        with pytest.raises(FrozenInstanceError):
            retrieved.outcome = TraceOutcome.FAILED  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            retrieved.spans[0].outcome = TraceOutcome.FAILED  # type: ignore[misc]
        with pytest.raises(TypeError):
            retrieved.spans[0].attributes["tampered"] = True  # type: ignore[index]

    # Stored state remains intact
    fresh = collector.find_by_correlation_id("corr-imm")
    assert fresh is not None
    assert fresh.outcome == TraceOutcome.SUCCEEDED
    assert "tampered" not in fresh.spans[0].attributes


def test_blocked_observer_cannot_stall_authoritative_execution() -> None:
    import threading
    import time

    session_factory = _make_session_factory()
    cap_registry = CapabilityRegistry()
    cap_registry.register(CalculatorCapability())

    bus = EventBus()
    gate = threading.Event()
    observed: list[str] = []

    def blocking_observer(evt: PicoEvent) -> None:
        gate.wait(timeout=5.0)
        observed.append(evt.event_type.value)

    bus.subscribe(None, blocking_observer)

    with session_factory() as db:
        engine = ToolExecutionEngine(db=db, capability_registry=cap_registry, event_bus=bus)
        t0 = time.perf_counter()
        submitted = engine.submit(
            capability_id="core.calculator",
            input_data={"expression": "2+2"},
            caller_permissions={"tools:calculate"},
            context_classification="INTERNAL",
            correlation_id="corr-nonblock",
        )
        terminal = asyncio.run(
            engine.execute(
                submitted.id,
                caller_permissions={"tools:calculate"},
                correlation_id="corr-nonblock",
            )
        )
        elapsed = time.perf_counter() - t0
        assert terminal.status == "succeeded"
        # Authoritative execution must not wait on the 5s-blocked observer
        assert elapsed < 1.0
        assert bus.queue_size >= 2

    # Unblock observer and drain
    gate.set()
    drained = bus.shutdown(drain=True)
    assert drained >= 2
    assert "execution.succeeded" in observed


def test_classification_propagation_for_sensitive_and_secret_executions() -> None:
    session_factory = _make_session_factory()
    cap_registry = CapabilityRegistry()
    cap_registry.register(CalculatorCapability())
    cap_registry.register(ValidateJsonCapability())

    bus = EventBus()
    internal_events: list[PicoEvent] = []
    secret_events: list[PicoEvent] = []
    bus.subscribe(None, internal_events.append, max_classification="INTERNAL")
    bus.subscribe(None, secret_events.append, max_classification="SECRET")

    for cls_label in ("SENSITIVE", "SECRET"):
        ctx = PicoAdapterContext(
            caller_permissions=frozenset({"tools:calculate"}),
            context_classification=cls_label,
            session_id=f"sess-{cls_label}",
            task_id=f"task-{cls_label}",
            correlation_id=f"corr-{cls_label}",
        )
        with session_factory() as db:
            executor = PicoOpenJarvisToolExecutor(
                context=ctx,
                db=db,
                capability_registry=cap_registry,
                event_bus=bus,
            )
            res = asyncio.run(
                executor.aexecute(
                    ToolCall(
                        id=f"call-{cls_label}",
                        name="pico_calculator",
                        arguments='{"expression":"3+4"}',
                    )
                )
            )
            assert res.success is True

    bus.drain()
    assert len(internal_events) == 0
    assert len(secret_events) > 0
    assert all(e.data_classification in ("SENSITIVE", "SECRET") for e in secret_events)


def test_event_metadata_bounds_and_no_arbitrary_str_conversion() -> None:
    class _SecretObj:
        def __str__(self) -> str:
            raise AssertionError("__str__ must never be called on arbitrary objects")

    with pytest.raises(TypeError, match="Unsupported event metadata value type"):
        PicoEvent(
            event_type=PicoEventType.EXECUTION_STARTED,
            metadata={"obj": _SecretObj()},
        )

    # Depth limit
    deep: dict[str, Any] = {"v": 1}
    for _ in range(MAX_METADATA_DEPTH + 1):
        deep = {"nest": deep}
    with pytest.raises(ValueError, match="maximum nesting depth"):
        PicoEvent(event_type=PicoEventType.EXECUTION_STARTED, metadata=deep)

    # Entry limit
    too_many = {f"k{i}": i for i in range(MAX_METADATA_ENTRIES + 1)}
    with pytest.raises(ValueError, match="maximum entries"):
        PicoEvent(event_type=PicoEventType.EXECUTION_STARTED, metadata=too_many)

    # String length limit
    with pytest.raises(ValueError, match="maximum length"):
        PicoEvent(
            event_type=PicoEventType.EXECUTION_STARTED,
            metadata={"status": "x" * (MAX_METADATA_STR_LEN + 1)},
        )


def test_queue_saturation_accounting_across_all_policies_and_engine_resilience() -> None:
    # 1. raise policy increments dropped_count on every rejected enqueue
    bus_raise = EventBus(max_queue_size=1, overflow_policy="raise")
    bus_raise.enqueue(PicoEventType.EXECUTION_SUBMITTED, correlation_id="c1")
    with pytest.raises(EventQueueFullError):
        bus_raise.enqueue(PicoEventType.EXECUTION_STARTED, correlation_id="c2")
    assert bus_raise.dropped_count == 1
    assert bus_raise.queue_size == 1

    # 2. drop_oldest and drop_newest also increment dropped_count consistently
    for policy in ("drop_oldest", "drop_newest"):
        b = EventBus(max_queue_size=1, overflow_policy=policy)
        b.enqueue(PicoEventType.EXECUTION_SUBMITTED, correlation_id="c1")
        b.enqueue(PicoEventType.EXECUTION_STARTED, correlation_id="c2")
        assert b.dropped_count == 1
        assert b.queue_size == 1

    # 3. Engine execution succeeds and Event Ledger stays authoritative even on saturated raise bus
    session_factory = _make_session_factory()
    cap_registry = CapabilityRegistry()
    cap_registry.register(CalculatorCapability())

    with session_factory() as db:
        engine = ToolExecutionEngine(
            db=db, capability_registry=cap_registry, event_bus=bus_raise
        )
        submitted = engine.submit(
            capability_id="core.calculator",
            input_data={"expression": "9+1"},
            caller_permissions={"tools:calculate"},
            context_classification="INTERNAL",
            correlation_id="corr-sat",
        )
        terminal = asyncio.run(
            engine.execute(
                submitted.id,
                caller_permissions={"tools:calculate"},
                correlation_id="corr-sat",
            )
        )
        assert terminal.status == "succeeded"
        assert terminal.verification_status == "passed"
        # submit + started + succeeded (3 events) all rejected by saturated queue
        assert bus_raise.dropped_count == 4

        ledger = EventLedgerRepository(db)
        ledger_types = [e.event_type for e in ledger.list_events(correlation_id="corr-sat")]
        assert "task_submitted" in ledger_types
        assert "execution_started" in ledger_types
        assert "execution_succeeded" in ledger_types


def test_adrain_dispatches_blocking_sync_observer_without_stalling_event_loop() -> None:
    import threading

    bus = EventBus()
    entered = threading.Event()
    gate = threading.Event()
    order: list[str] = []

    def bad_sync_observer(_evt: PicoEvent) -> None:
        order.append("bad_sync")
        raise RuntimeError("boom")

    def blocking_sync_observer(evt: PicoEvent) -> None:
        entered.set()
        gate.wait(timeout=5.0)
        order.append(f"sync:{evt.event_type.value}")

    async def async_observer(evt: PicoEvent) -> None:
        await asyncio.sleep(0.001)
        order.append(f"async:{evt.event_type.value}")

    bus.subscribe(PicoEventType.EXECUTION_STARTED, bad_sync_observer)
    bus.subscribe(PicoEventType.EXECUTION_STARTED, blocking_sync_observer)
    bus.subscribe(PicoEventType.EXECUTION_STARTED, async_observer)
    bus.enqueue(PicoEventType.EXECUTION_STARTED, correlation_id="corr-async-nonblock")

    async def _scenario() -> list[int]:
        drain_task = asyncio.create_task(bus.adrain())
        # Wait until the sync observer is actively blocked on the worker thread
        while not entered.is_set():
            await asyncio.sleep(0.005)

        # Unrelated coroutine must continue making progress while sync observer is blocked
        ticks: list[int] = []
        for i in range(5):
            await asyncio.sleep(0.005)
            ticks.append(i)
        assert not drain_task.done()

        # Release the sync observer and verify drain finishes cleanly
        gate.set()
        drained = await drain_task
        assert drained == 1
        return ticks

    ticks = asyncio.run(_scenario())
    assert ticks == [0, 1, 2, 3, 4]
    assert order == [
        "bad_sync",
        "sync:execution.started",
        "async:execution.started",
    ]
    assert bus.subscriber_error_count == 1
