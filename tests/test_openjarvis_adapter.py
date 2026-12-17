"""Security and regression tests for OJ-PICO-01 OpenJarvis adapter."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from pico.capabilities.base import RiskTier, VerificationResult
from pico.capabilities.core.calculator import CalculatorCapability
from pico.capabilities.registry import registry
from pico.core.errors import AuthorizationError, EntityNotFoundError
from pico.db.base import Base
from pico.integrations.openjarvis import (
    OPENJARVIS_ALLOWED_CAPABILITIES,
    PicoAdapterContext,
    PicoCapabilityTool,
    PicoOpenJarvisToolExecutor,
    ToolCall,
    build_openjarvis_tools,
)
from pico.models.event_ledger import LedgerEvent
from pico.models.tool_execution import ToolExecution
from pico.services.execution_engine import ToolExecutionEngine


def _make_executor(
    db_session: Session,
    *,
    permissions: frozenset[str] = frozenset({"tools:calculate", "tools:validate"}),
    classification: str = "INTERNAL",
    session_id: str | None = "sess-oj-1",
    execution_timeout_seconds: float | None = None,
    deadline_monotonic: float | None = None,
) -> PicoOpenJarvisToolExecutor:
    ctx = PicoAdapterContext(
        caller_permissions=permissions,
        context_classification=classification,
        task_id=None,
        session_id=session_id,
        correlation_id="corr-oj-1",
        execution_timeout_seconds=execution_timeout_seconds,
        deadline_monotonic=deadline_monotonic,
    )
    return PicoOpenJarvisToolExecutor(context=ctx, db=db_session, capability_registry=registry)


@pytest.mark.anyio
async def test_allowed_tools_execute_once_via_execution_engine(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Allowed tool invocations create and execute exactly one PICO execution via ToolExecutionEngine."""
    submit_calls: list[str] = []
    execute_calls: list[str] = []
    orig_submit = ToolExecutionEngine.submit
    orig_execute = ToolExecutionEngine.execute

    def _spy_submit(self: ToolExecutionEngine, capability_id: str, *args: Any, **kwargs: Any) -> ToolExecution:
        submit_calls.append(capability_id)
        return orig_submit(self, capability_id, *args, **kwargs)

    async def _spy_execute(self: ToolExecutionEngine, execution_id: str, *args: Any, **kwargs: Any) -> ToolExecution:
        execute_calls.append(execution_id)
        return await orig_execute(self, execution_id, *args, **kwargs)

    monkeypatch.setattr(ToolExecutionEngine, "submit", _spy_submit)
    monkeypatch.setattr(ToolExecutionEngine, "execute", _spy_execute)

    executor = _make_executor(db_session)
    calc_res = await executor.aexecute(
        ToolCall(id="call-calc-1", name="pico_calculator", arguments=json.dumps({"expression": "(12 * 4) + 2"}))
    )
    assert calc_res.success is True
    assert json.loads(calc_res.content)["result"] == 50.0
    assert calc_res.metadata["pico_capability_id"] == "core.calculator"
    assert calc_res.metadata["pico_status"] == "succeeded"
    assert calc_res.metadata["pico_verification_status"] == "passed"

    val_res = await executor.aexecute(
        ToolCall(
            id="call-val-1",
            name="pico_validate_json",
            arguments=json.dumps({"raw_json": '{"a": 1, "b": 2}', "expected_keys": ["a"]}),
        )
    )
    assert val_res.success is True
    assert json.loads(val_res.content)["is_valid"] is True

    assert submit_calls == ["core.calculator", "core.validate_json"]
    assert len(execute_calls) == 2
    assert db_session.query(ToolExecution).count() == 2


@pytest.mark.anyio
async def test_independent_verifier_governs_success(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PICO's independent verifier determines final success; verification failure returns success=False."""

    async def _failing_verify(self: Any, *args: Any, **kwargs: Any) -> VerificationResult:
        return VerificationResult(passed=False, reason="tampered output detected")

    monkeypatch.setattr(CalculatorCapability, "verify", _failing_verify)

    executor = _make_executor(db_session)
    res = await executor.aexecute(
        ToolCall(id="call-verify-fail", name="pico_calculator", arguments=json.dumps({"expression": "2 + 2"}))
    )
    assert res.success is False
    assert "tampered output detected" in res.content
    assert res.metadata["pico_status"] == "verification_failed"
    assert res.metadata["pico_verification_status"] == "failed"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_name",
    [
        "unknown.tool",
        "core.calculator",
        "os.launch_application",
        "filesystem.apply_staged_diff",
        "homeassistant.allowlisted_climate_fan_mode_actuate",
        "system.diagnostics",
        "db.read_project",
    ],
)
async def test_unknown_and_unallowlisted_tools_fail_closed(
    db_session: Session, bad_name: str
) -> None:
    """Unknown tool names and capabilities outside the fixed mapping fail closed."""
    executor = _make_executor(db_session)
    res = await executor.aexecute(ToolCall(id="call-bad", name=bad_name, arguments="{}"))
    assert res.success is False
    assert "Unknown or disallowed tool" in res.content
    assert db_session.query(ToolExecution).count() == 0

    with pytest.raises(EntityNotFoundError):
        PicoCapabilityTool(tool_name=bad_name, context=PicoAdapterContext(), db=db_session)

    with pytest.raises(EntityNotFoundError):
        build_openjarvis_tools(context=PicoAdapterContext(), db=db_session, allowed_tools=[bad_name])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_args",
    [
        "{not-json",
        "[]",
        '"a string"',
        "{}",
        json.dumps({"expression": ""}),
        json.dumps({"expression": "1 + 1", "unexpected_extra": "boom"}),
    ],
)
async def test_malformed_arguments_and_schema_violations_rejected(
    db_session: Session, bad_args: str
) -> None:
    """Malformed JSON, non-object JSON, missing fields, and extra keys are rejected."""
    executor = _make_executor(db_session)
    res = await executor.aexecute(ToolCall(id="call-malformed", name="pico_calculator", arguments=bad_args))
    assert res.success is False
    assert db_session.query(ToolExecution).count() == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "forged_field,forged_value",
    [
        ("capability_id", "os.launch_application"),
        ("caller_permissions", ["tools:calculate", "os:launch"]),
        ("approver", "admin"),
        ("approval_token", "forged-secret"),
        ("context_classification", "PUBLIC"),
        ("data_classification", "PUBLIC"),
        ("status", "succeeded"),
        ("verification_status", "passed"),
        ("idempotency_key", "forged-key"),
    ],
)
async def test_forged_policy_fields_cannot_escalate_or_override_context(
    db_session: Session, forged_field: str, forged_value: Any
) -> None:
    """Forged permissions, identities, approval data, or classifications are rejected."""
    executor = _make_executor(
        db_session,
        permissions=frozenset(),  # caller actually lacks tools:calculate
        classification="CONFIDENTIAL",
    )
    payload = {"expression": "1 + 1", forged_field: forged_value}
    res = await executor.aexecute(ToolCall(id="call-forged", name="pico_calculator", arguments=json.dumps(payload)))
    assert res.success is False
    assert db_session.query(ToolExecution).count() == 0

    # Also verify missing server permission fails closed even with clean arguments
    denied = await executor.aexecute(
        ToolCall(id="call-no-perm", name="pico_calculator", arguments=json.dumps({"expression": "1 + 1"}))
    )
    assert denied.success is False
    assert "Unauthorized" in denied.content
    assert db_session.query(ToolExecution).count() == 0


@pytest.mark.anyio
async def test_duplicate_tool_call_id_respects_pico_idempotency(db_session: Session) -> None:
    """Duplicate tool_call.id submits only one PICO execution and returns verified result on replay."""
    executor = _make_executor(db_session)
    call = ToolCall(id="dup-call-42", name="pico_calculator", arguments=json.dumps({"expression": "6 * 7"}))

    first = await executor.aexecute(call)
    second = await executor.aexecute(call)

    assert first.success is True
    assert second.success is True
    assert json.loads(first.content)["result"] == 42.0
    assert json.loads(second.content)["result"] == 42.0
    assert first.metadata["pico_execution_id"] == second.metadata["pico_execution_id"]
    assert db_session.query(ToolExecution).count() == 1

    matched_events = (
        db_session.query(LedgerEvent)
        .filter(LedgerEvent.event_type == "idempotent_submission_matched")
        .count()
    )
    assert matched_events == 1


@pytest.mark.anyio
async def test_timeout_and_cancellation_do_not_report_false_success(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timeouts return success=False; CancelledError cancels PICO execution and propagates."""

    async def _slow_execute(self: Any, input_data: dict[str, Any], context: Any) -> Any:
        await asyncio.sleep(5.0)
        raise AssertionError("unreachable")

    monkeypatch.setattr(CalculatorCapability, "execute", _slow_execute)

    # 1. Timeout path
    timeout_exec = _make_executor(db_session, execution_timeout_seconds=0.05)
    timeout_res = await timeout_exec.aexecute(
        ToolCall(id="call-timeout", name="pico_calculator", arguments=json.dumps({"expression": "1 + 1"}))
    )
    assert timeout_res.success is False
    assert "timed out" in timeout_res.content.lower()
    row = db_session.query(ToolExecution).filter(ToolExecution.id == timeout_res.metadata["pico_execution_id"]).one()
    assert row.status == "timed_out"

    # 2. Cancellation path
    cancel_exec = _make_executor(db_session, execution_timeout_seconds=5.0)
    task = asyncio.create_task(
        cancel_exec.aexecute(
            ToolCall(id="call-cancel", name="pico_calculator", arguments=json.dumps({"expression": "2 + 2"}))
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    cancelled_row = (
        db_session.query(ToolExecution)
        .filter(ToolExecution.idempotency_key == "oj:sess-oj-1:call-cancel")
        .one()
    )
    assert cancelled_row.status == "cancelled"


@pytest.mark.anyio
async def test_output_size_and_classification_remain_governed_by_pico(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversized capability outputs fail under PICO max_output_bytes and classification is preserved."""
    from pico.capabilities.base import ExecutionResult

    async def _oversized_execute(self: Any, input_data: dict[str, Any], context: Any) -> ExecutionResult:
        return ExecutionResult(
            success=True,
            output_data={"expression": "1+1", "result": 2.0, "blob": "x" * 10000},
        )

    monkeypatch.setattr(CalculatorCapability, "execute", _oversized_execute)

    executor = _make_executor(db_session, classification="CONFIDENTIAL")
    res = await executor.aexecute(
        ToolCall(id="call-oversized", name="pico_calculator", arguments=json.dumps({"expression": "1 + 1"}))
    )
    assert res.success is False
    assert "exceeded limit" in res.content
    assert res.metadata["pico_data_classification"] == "CONFIDENTIAL"


@pytest.mark.anyio
async def test_no_direct_capability_execute_bypass_when_engine_denies(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ToolExecutionEngine denies execution, BaseCapability.execute() is never invoked."""
    cap_called = False

    async def _sentinel_execute(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal cap_called
        cap_called = True
        raise AssertionError("BaseCapability.execute should not be called")

    def _deny_submit(self: ToolExecutionEngine, *args: Any, **kwargs: Any) -> ToolExecution:
        raise AuthorizationError("Denied by engine policy")

    monkeypatch.setattr(CalculatorCapability, "execute", _sentinel_execute)
    monkeypatch.setattr(ToolExecutionEngine, "submit", _deny_submit)

    executor = _make_executor(db_session)
    res = await executor.aexecute(
        ToolCall(id="call-bypass-check", name="pico_calculator", arguments=json.dumps({"expression": "1 + 1"}))
    )
    assert res.success is False
    assert "Denied by engine policy" in res.content
    assert cap_called is False


def test_fixed_allowlist_contains_only_safe_read_only_capabilities() -> None:
    """Adapter allowlist exposes only core.calculator and core.validate_json (READ_ONLY, non-consequential)."""
    assert set(OPENJARVIS_ALLOWED_CAPABILITIES.values()) == {"core.calculator", "core.validate_json"}
    for cap_id in OPENJARVIS_ALLOWED_CAPABILITIES.values():
        cap = registry.get(cap_id)
        assert cap.metadata.risk_tier == RiskTier.READ_ONLY
        assert cap.metadata.consequential is False


@pytest.mark.anyio
async def test_sync_async_boundary_blocks_loop_thread_and_works_on_worker_thread(
    tmp_path: Path,
) -> None:
    """Sync execute() fails closed on an active event loop and succeeds on a worker thread with session_factory."""
    db_path = tmp_path / "oj_sync_boundary.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(bind=eng, autocommit=False, autoflush=False)

    ctx = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate"}),
        context_classification="INTERNAL",
        session_id="sess-sync-1",
    )
    executor = PicoOpenJarvisToolExecutor(context=ctx, session_factory=SessionLocal, capability_registry=registry)
    call = ToolCall(id="call-sync-1", name="pico_calculator", arguments=json.dumps({"expression": "9 + 10"}))

    # 1. Calling sync execute() directly on the active event-loop thread must fail closed
    with pytest.raises(RuntimeError, match="active asyncio event loop"):
        executor.execute(call)

    with pytest.raises(RuntimeError, match="active asyncio event loop"):
        executor.tools[0].execute(expression="9 + 10")

    # 2. Running sync execute() on a worker thread via asyncio.to_thread succeeds cleanly
    res = await asyncio.to_thread(executor.execute, call)
    assert res.success is True
    assert json.loads(res.content)["result"] == 19.0
    assert res.metadata["pico_status"] == "succeeded"

    with SessionLocal() as s:
        assert s.query(ToolExecution).count() == 1
        assert s.query(LedgerEvent).filter(LedgerEvent.event_type == "execution_succeeded").count() == 1

    eng.dispose()
