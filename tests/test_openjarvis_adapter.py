"""Security and regression tests for OJ-PICO-01 OpenJarvis adapter."""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import json
import math
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from pico.capabilities.base import RiskTier, VerificationResult
from pico.capabilities.core.calculator import CalculatorCapability
from pico.capabilities.core.validate_json import ValidateJsonCapability
from pico.capabilities.registry import registry
from pico.core.errors import AuthorizationError, EntityNotFoundError, ValidationError
from pico.db.base import Base
from pico.integrations.openjarvis import (
    OPENJARVIS_ALLOWED_CAPABILITIES,
    PicoAdapterContext,
    PicoCapabilityTool,
    PicoOpenJarvisToolExecutor,
    ToolCall,
    bind_pico_executor_to_agent,
    build_openjarvis_tools,
)
from pico.integrations.openjarvis.adapter import _compute_effective_timeout, _derive_idempotency_key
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
        classification="SENSITIVE",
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

    cancel_key = _derive_idempotency_key("call-cancel", cancel_exec._context)
    cancelled_row = (
        db_session.query(ToolExecution)
        .filter(ToolExecution.idempotency_key == cancel_key)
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

    executor = _make_executor(db_session, classification="SENSITIVE")
    res = await executor.aexecute(
        ToolCall(id="call-oversized", name="pico_calculator", arguments=json.dumps({"expression": "1 + 1"}))
    )
    assert res.success is False
    assert "exceeded limit" in res.content
    assert res.metadata["pico_data_classification"] == "SENSITIVE"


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
    tmp_path: Path, db_session: Session
) -> None:
    """Sync execute() requires session_factory, blocks loop thread, and isolates Sessions across worker threads."""
    db_path = tmp_path / "oj_sync_boundary.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(bind=eng, autocommit=False, autoflush=False)

    # 1. Caller-owned db Session without session_factory must fail closed on sync execute()
    db_only_ctx = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate"}),
        context_classification="INTERNAL",
        session_id="sess-db-only",
    )
    db_only_executor = PicoOpenJarvisToolExecutor(
        context=db_only_ctx, db=db_session, capability_registry=registry
    )
    with pytest.raises(ValidationError, match="requires session_factory"):
        await asyncio.to_thread(
            db_only_executor.execute,
            ToolCall(id="call-db-only", name="pico_calculator", arguments=json.dumps({"expression": "1 + 1"})),
        )
    with pytest.raises(ValidationError, match="requires session_factory"):
        await asyncio.to_thread(db_only_executor.tools[0].execute, expression="1 + 1")

    seen_sessions: list[tuple[int, int]] = []
    seen_lock = threading.Lock()

    def _tracking_session_factory() -> Session:
        sess = SessionLocal()
        with seen_lock:
            seen_sessions.append((threading.get_ident(), id(sess)))
        return sess

    ctx = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate"}),
        context_classification="INTERNAL",
        session_id="sess-sync-1",
    )
    executor = PicoOpenJarvisToolExecutor(
        context=ctx, session_factory=_tracking_session_factory, capability_registry=registry
    )
    call = ToolCall(id="call-sync-1", name="pico_calculator", arguments=json.dumps({"expression": "9 + 10"}))

    # 2. Calling sync execute() directly on the active event-loop thread must fail closed
    with pytest.raises(RuntimeError, match="active asyncio event loop"):
        executor.execute(call)

    with pytest.raises(RuntimeError, match="active asyncio event loop"):
        executor.tools[0].execute(expression="9 + 10")

    # 3. Concurrent sync calls on worker threads obtain independent Sessions and succeed
    call_a = ToolCall(id="call-sync-a", name="pico_calculator", arguments=json.dumps({"expression": "9 + 10"}))
    call_b = ToolCall(id="call-sync-b", name="pico_calculator", arguments=json.dumps({"expression": "20 + 22"}))
    res_a, res_b = await asyncio.gather(
        asyncio.to_thread(executor.execute, call_a),
        asyncio.to_thread(executor.execute, call_b),
    )
    assert res_a.success is True
    assert res_b.success is True
    assert json.loads(res_a.content)["result"] == 19.0
    assert json.loads(res_b.content)["result"] == 42.0
    assert len(seen_sessions) == 2
    assert len({sess_id for _, sess_id in seen_sessions}) == 2

    with SessionLocal() as s:
        assert s.query(ToolExecution).count() == 2
        assert s.query(LedgerEvent).filter(LedgerEvent.event_type == "execution_succeeded").count() == 2

    eng.dispose()


@pytest.mark.anyio
async def test_upstream_orchestrator_executor_contract_and_discovery(tmp_path: Path) -> None:
    """Executor exposes every method/attribute required by upstream OrchestratorAgent and executes end-to-end."""
    db_path = tmp_path / "oj_contract.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(bind=eng, autocommit=False, autoflush=False)

    ctx = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate", "tools:validate"}),
        context_classification="INTERNAL",
        session_id="sess-contract-1",
    )
    executor = PicoOpenJarvisToolExecutor(
        context=ctx, session_factory=SessionLocal, capability_registry=registry
    )

    # Contract attributes/methods used by upstream ToolUsingAgent & OrchestratorAgent
    for attr in ("begin_session", "get_openai_tools", "execute", "tools"):
        assert hasattr(executor, attr)

    def _run_orchestrator_contract() -> tuple[list[dict[str, Any]], str]:
        executor.begin_session(["Compute 3 * 7"])
        openai_tools = executor.get_openai_tools()
        assert openai_tools == executor.openai_tools()
        tool_names = [t["function"]["name"] for t in openai_tools]
        assert tool_names == ["pico_calculator", "pico_validate_json"]
        res = executor.execute(
            ToolCall(id="orch_1", name="pico_calculator", arguments=json.dumps({"expression": "3 * 7"}))
        )
        assert res.success is True
        return openai_tools, res.content

    tools_schema, content = await asyncio.to_thread(_run_orchestrator_contract)
    assert len(tools_schema) == 2
    assert json.loads(content)["result"] == 21.0
    eng.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("classification", ["PUBLIC", "INTERNAL", "SENSITIVE", "SECRET"])
async def test_canonical_classifications_accepted_and_non_canonical_rejected(
    db_session: Session, classification: str
) -> None:
    """All four canonical PICO classifications are preserved; non-canonical labels are rejected."""
    executor = _make_executor(db_session, classification=classification)
    res = await executor.aexecute(
        ToolCall(
            id=f"call-cls-{classification}",
            name="pico_calculator",
            arguments=json.dumps({"expression": "1 + 2"}),
        )
    )
    assert res.success is True
    assert res.metadata["pico_data_classification"] == classification
    row = db_session.query(ToolExecution).filter(ToolExecution.id == res.metadata["pico_execution_id"]).one()
    assert row.data_classification == classification


@pytest.mark.parametrize("bad_cls", ["CONFIDENTIAL", "RESTRICTED", "TOP_SECRET", "", "public"])
def test_non_canonical_classifications_rejected(bad_cls: str) -> None:
    """Non-canonical classification labels fail closed in PicoAdapterContext."""
    with pytest.raises(ValidationError, match="Invalid context_classification"):
        PicoAdapterContext(context_classification=bad_cls)


@pytest.mark.anyio
async def test_idempotency_replay_binding_and_adversarial_mismatches(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Idempotency replays require matching capability, input digest, and current caller permissions."""
    calc_exec_count = 0
    val_exec_count = 0
    orig_calc_execute = CalculatorCapability.execute
    orig_val_execute = ValidateJsonCapability.execute

    async def _count_calc(self: CalculatorCapability, *args: Any, **kwargs: Any) -> Any:
        nonlocal calc_exec_count
        calc_exec_count += 1
        return await orig_calc_execute(self, *args, **kwargs)

    async def _count_val(self: ValidateJsonCapability, *args: Any, **kwargs: Any) -> Any:
        nonlocal val_exec_count
        val_exec_count += 1
        return await orig_val_execute(self, *args, **kwargs)

    monkeypatch.setattr(CalculatorCapability, "execute", _count_calc)
    monkeypatch.setattr(ValidateJsonCapability, "execute", _count_val)

    executor = _make_executor(db_session, session_id="sess-replay-1")
    same_call = ToolCall(
        id="replay-id-1", name="pico_calculator", arguments=json.dumps({"expression": "5 + 5"})
    )

    # 1. Identical ID + identical arguments returns verified execution
    first = await executor.aexecute(same_call)
    second = await executor.aexecute(same_call)
    assert first.success is True
    assert second.success is True
    assert first.metadata["pico_execution_id"] == second.metadata["pico_execution_id"]
    assert calc_exec_count == 1

    # 2. Same ID + changed arguments is rejected
    changed_args_res = await executor.aexecute(
        ToolCall(id="replay-id-1", name="pico_calculator", arguments=json.dumps({"expression": "9 + 9"}))
    )
    assert changed_args_res.success is False
    assert "mismatch" in changed_args_res.content.lower()
    assert calc_exec_count == 1

    # 3. Same ID reused for the other allowlisted tool is rejected
    wrong_tool_res = await executor.aexecute(
        ToolCall(id="replay-id-1", name="pico_validate_json", arguments=json.dumps({"raw_json": "{}"}))
    )
    assert wrong_tool_res.success is False
    assert "mismatch" in wrong_tool_res.content.lower()
    assert calc_exec_count == 1
    assert val_exec_count == 0

    # 4. Same ID replayed after required permission removal is rejected
    revoked_executor = _make_executor(
        db_session, permissions=frozenset(), session_id="sess-replay-1"
    )
    revoked_res = await revoked_executor.aexecute(same_call)
    assert revoked_res.success is False
    assert "Unauthorized" in revoked_res.content
    assert calc_exec_count == 1

    # 5. Missing both session_id and task_id fails closed for idempotent tool_call.id
    unscoped_executor = PicoOpenJarvisToolExecutor(
        context=PicoAdapterContext(
            caller_permissions=frozenset({"tools:calculate"}),
            context_classification="INTERNAL",
            session_id=None,
            task_id=None,
        ),
        db=db_session,
        capability_registry=registry,
    )
    unscoped_res = await unscoped_executor.aexecute(
        ToolCall(id="global-call-1", name="pico_calculator", arguments=json.dumps({"expression": "1 + 1"}))
    )
    assert unscoped_res.success is False
    assert "session_id or task_id" in unscoped_res.content
    assert calc_exec_count == 1

    # 6. Different session_id is isolated (does not reuse sess-replay-1's execution)
    other_session_exec = PicoOpenJarvisToolExecutor(
        context=PicoAdapterContext(
            caller_permissions=frozenset({"tools:calculate"}),
            context_classification="INTERNAL",
            session_id="sess-replay-other",
        ),
        db=db_session,
        capability_registry=registry,
    )
    other_sess_res = await other_session_exec.aexecute(same_call)
    assert other_sess_res.success is True
    assert other_sess_res.metadata["pico_execution_id"] != first.metadata["pico_execution_id"]
    assert calc_exec_count == 2

    # 7. Replay binding rejects cross-classification, cross-task, or cross-session collisions
    orig_exec_row = (
        db_session.query(ToolExecution)
        .filter(ToolExecution.id == first.metadata["pico_execution_id"])
        .one()
    )
    monkeypatch.setattr(ToolExecutionEngine, "submit", lambda *args, **kwargs: orig_exec_row)

    wrong_cls_exec = _make_executor(db_session, classification="SENSITIVE", session_id="sess-replay-1")
    wrong_cls_res = await wrong_cls_exec.aexecute(same_call)
    assert wrong_cls_res.success is False
    assert "classification" in wrong_cls_res.content.lower()
    assert calc_exec_count == 2

    wrong_task_exec = PicoOpenJarvisToolExecutor(
        context=PicoAdapterContext(
            caller_permissions=frozenset({"tools:calculate"}),
            context_classification="INTERNAL",
            session_id="sess-replay-1",
            task_id="other-task-id",
        ),
        db=db_session,
        capability_registry=registry,
    )
    wrong_task_res = await wrong_task_exec.aexecute(same_call)
    assert wrong_task_res.success is False
    assert "task" in wrong_task_res.content.lower()
    assert calc_exec_count == 2

    wrong_sess_replay_exec = _make_executor(db_session, classification="INTERNAL", session_id="sess-hijack")
    wrong_sess_replay_res = await wrong_sess_replay_exec.aexecute(same_call)
    assert wrong_sess_replay_res.success is False
    assert "session" in wrong_sess_replay_res.content.lower()
    assert calc_exec_count == 2


@pytest.mark.anyio
async def test_bind_pico_executor_to_agent_replaces_internal_executor_and_guards_middleware(
    tmp_path: Path,
) -> None:
    """bind_pico_executor_to_agent replaces upstream ToolExecutor and fails closed on active host policies."""
    db_path = tmp_path / "oj_bind_agent.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(bind=eng, autocommit=False, autoflush=False)

    class _DummyUpstreamExecutor:
        def __init__(self, **kwargs: Any) -> None:
            self._capability_policy = kwargs.get("capability_policy")
            self._rate_limiter = kwargs.get("rate_limiter")
            self._boundary_guard = kwargs.get("boundary_guard")
            self._confirm_callback = kwargs.get("confirm_callback")
            self.called = False

        def execute(self, tc: ToolCall) -> Any:
            self.called = True
            raise AssertionError("Upstream executor must not be called after binding")

    class _HarnessAgent:
        def __init__(self, **kwargs: Any) -> None:
            self._tools: list[Any] = []
            self._executor: Any = _DummyUpstreamExecutor(**kwargs)

        def run(self, prompt: str) -> tuple[list[dict[str, Any]], str]:
            self._executor.begin_session([prompt])
            tools_schema = self._executor.get_openai_tools()
            res = self._executor.execute(
                ToolCall(id="bind-1", name="pico_calculator", arguments=json.dumps({"expression": "8 * 8"}))
            )
            assert res.success is True
            return tools_schema, res.content

    ctx = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate", "tools:validate"}),
        context_classification="INTERNAL",
        session_id="sess-bind-1",
    )
    pico_exec = PicoOpenJarvisToolExecutor(
        context=ctx, session_factory=SessionLocal, capability_registry=registry
    )

    # 1. Host agents with active middleware policies must fail closed
    for policy_kw in ("capability_policy", "rate_limiter", "boundary_guard", "confirm_callback"):
        guarded_agent = _HarnessAgent(**{policy_kw: object()})
        with pytest.raises(AuthorizationError, match="middleware policy"):
            bind_pico_executor_to_agent(guarded_agent, pico_exec)

    # 2. Invalid agent object or invalid executor type fails closed
    with pytest.raises(ValidationError, match="ToolUsingAgent contract"):
        bind_pico_executor_to_agent(object(), pico_exec)

    for bad_exec in (None, object(), _DummyUpstreamExecutor()):
        with pytest.raises(ValidationError, match="PicoOpenJarvisToolExecutor"):
            bind_pico_executor_to_agent(_HarnessAgent(), bad_exec)  # type: ignore[arg-type]

    # 3. Clean agent binding replaces _executor and _tools and routes execution to PICO
    agent = _HarnessAgent()
    upstream_exec = agent._executor
    bound = bind_pico_executor_to_agent(agent, pico_exec)
    assert bound._executor is pico_exec
    assert len(bound._tools) == 2

    # 4. Repeated binding on the same agent or reusing a bound executor fails closed
    second_exec = PicoOpenJarvisToolExecutor(
        context=ctx, session_factory=SessionLocal, capability_registry=registry
    )
    with pytest.raises(ValidationError, match="already bound"):
        bind_pico_executor_to_agent(bound, second_exec)
    with pytest.raises(ValidationError, match="already bound"):
        bind_pico_executor_to_agent(_HarnessAgent(), pico_exec)

    tools_schema, content = await asyncio.to_thread(bound.run, "Compute 8 * 8")
    assert upstream_exec.called is False
    assert [t["function"]["name"] for t in tools_schema] == ["pico_calculator", "pico_validate_json"]
    assert json.loads(content)["result"] == 64.0
    eng.dispose()


@pytest.mark.anyio
async def test_immutable_context_lifecycle_and_cross_request_isolation(
    tmp_path: Path,
) -> None:
    """Option A: executor/context are immutable; sequential and concurrent runs never leak auth or classification."""
    db_path = tmp_path / "oj_context_isolation.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(bind=eng, autocommit=False, autoflush=False)

    ctx_allowed = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate"}),
        context_classification="SECRET",
        session_id="sess-ctx-a",
        task_id="task-ctx-a",
    )
    ctx_denied = PicoAdapterContext(
        caller_permissions=frozenset(),
        context_classification="PUBLIC",
        session_id="sess-ctx-b",
        task_id="task-ctx-b",
    )
    exec_allowed = PicoOpenJarvisToolExecutor(
        context=ctx_allowed, session_factory=SessionLocal, capability_registry=registry
    )
    exec_denied = PicoOpenJarvisToolExecutor(
        context=ctx_denied, session_factory=SessionLocal, capability_registry=registry
    )

    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx_allowed.context_classification = "PUBLIC"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        exec_allowed.context = ctx_denied  # type: ignore[misc]

    call = ToolCall(id="shared-call-1", name="pico_calculator", arguments=json.dumps({"expression": "4 + 5"}))

    # Sequential and concurrent invocations across distinct contexts remain strictly isolated
    res_a1, res_b1 = await asyncio.gather(
        asyncio.to_thread(exec_allowed.execute, call),
        asyncio.to_thread(exec_denied.execute, call),
    )
    res_b2 = await asyncio.to_thread(exec_denied.execute, call)

    assert res_a1.success is True
    assert res_a1.metadata["pico_data_classification"] == "SECRET"
    assert res_b1.success is False
    assert "Unauthorized" in res_b1.content
    assert res_b2.success is False
    assert "Unauthorized" in res_b2.content

    with SessionLocal() as s:
        rows = s.query(ToolExecution).all()
        assert len(rows) == 1
        assert rows[0].data_classification == "SECRET"
        assert rows[0].session_id == "sess-ctx-a"

    eng.dispose()


@pytest.mark.anyio
async def test_sync_agent_via_asyncio_to_thread_parallel_tools_and_honest_failures(
    tmp_path: Path,
) -> None:
    """Async server invokes sync OrchestratorAgent.run via asyncio.to_thread with isolated parallel Sessions."""
    db_path = tmp_path / "oj_parallel_agent.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(bind=eng, autocommit=False, autoflush=False)

    main_thread_id = threading.get_ident()
    tool_thread_ids: list[int] = []
    session_ids: list[int] = []
    track_lock = threading.Lock()

    def _tracked_session_factory() -> Session:
        sess = SessionLocal()
        with track_lock:
            tool_thread_ids.append(threading.get_ident())
            session_ids.append(id(sess))
        return sess

    class _ParallelOrchestratorHarness:
        def __init__(self) -> None:
            self._tools: list[Any] = []
            self._executor: Any = object()

        def run(self, input: str, context: Any = None, **kwargs: Any) -> dict[str, Any]:
            assert context == {"request_id": "req-1"}
            self._executor.begin_session([input])
            calls = [
                ToolCall(id="par-1", name="pico_calculator", arguments=json.dumps({"expression": "10 + 5"})),
                ToolCall(id="par-2", name="pico_validate_json", arguments=json.dumps({"raw_json": '{"ok": true}'})),
                ToolCall(id="par-err", name="pico_calculator", arguments=json.dumps({"expression": "1 / 0"})),
            ]
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(self._executor.execute, calls))
            return {"results": results}

    ctx = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate", "tools:validate"}),
        context_classification="INTERNAL",
        session_id="sess-parallel-1",
    )
    pico_exec = PicoOpenJarvisToolExecutor(
        context=ctx, session_factory=_tracked_session_factory, capability_registry=registry
    )
    agent = bind_pico_executor_to_agent(_ParallelOrchestratorHarness(), pico_exec)

    out = await asyncio.to_thread(agent.run, "Run parallel tools", context={"request_id": "req-1"})
    r_calc, r_val, r_err = out["results"]

    assert r_calc.success is True
    assert json.loads(r_calc.content)["result"] == 15.0
    assert r_val.success is True
    assert json.loads(r_val.content)["is_valid"] is True
    assert r_err.success is False
    assert "Division by zero" in r_err.content

    assert len(session_ids) == 3
    assert len(set(session_ids)) == 3
    assert all(tid != main_thread_id for tid in tool_thread_ids)

    eng.dispose()


@pytest.mark.anyio
async def test_caller_permissions_collection_is_defensively_copied_and_immutable(
    db_session: Session,
) -> None:
    """Mutating the original permissions set after PicoAdapterContext creation cannot alter executor policy."""
    orig_perms = {"tools:calculate"}
    ctx = PicoAdapterContext(
        caller_permissions=orig_perms,  # type: ignore[arg-type]
        context_classification="INTERNAL",
        session_id="sess-immut-1",
    )
    # Mutate original collection after context construction
    orig_perms.clear()
    orig_perms.add("tools:validate")

    assert isinstance(ctx.caller_permissions, frozenset)
    assert ctx.caller_permissions == frozenset({"tools:calculate"})

    executor = PicoOpenJarvisToolExecutor(
        context=ctx, db=db_session, capability_registry=registry
    )
    assert executor.context.caller_permissions == frozenset({"tools:calculate"})

    # Original permission still works despite orig_perms.clear()
    calc_res = await executor.aexecute(
        ToolCall(id="immut-1", name="pico_calculator", arguments=json.dumps({"expression": "2 + 3"}))
    )
    assert calc_res.success is True
    assert json.loads(calc_res.content)["result"] == 5.0

    # Mutated-in permission ('tools:validate') was NOT inherited by ctx
    val_res = await executor.aexecute(
        ToolCall(id="immut-2", name="pico_validate_json", arguments=json.dumps({"raw_json": "{}"}))
    )
    assert val_res.success is False
    assert "Unauthorized" in val_res.content


def test_deadline_precision_sub_10ms_and_non_finite_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Remaining deadlines < 10 ms are never rounded up; NaN/inf deadlines are rejected."""
    for bad_val in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValidationError, match="deadline_monotonic must be finite"):
            PicoAdapterContext(deadline_monotonic=bad_val)
        with pytest.raises(ValidationError, match="execution_timeout_seconds must be finite"):
            PicoAdapterContext(execution_timeout_seconds=bad_val)

    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    cap = registry.get("core.calculator")
    ctx = PicoAdapterContext(deadline_monotonic=100.004)
    effective = _compute_effective_timeout(cap, ctx)
    assert 0 < effective < 0.01
    assert math.isclose(effective, 0.004, rel_tol=1e-9)


@pytest.mark.anyio
async def test_adapter_lifecycle_pairing_all_exit_paths_and_fallback_correlation(
    db_session: Session,
) -> None:
    """Findings C, M, O: every TOOL_CALL_START has a unique span_id and matching TOOL_CALL_END."""
    from pico.observability.event_bus import EventBus, PicoEventType
    from pico.observability.trace_collector import TraceCollector, TraceOutcome

    bus = EventBus(record_history=True)
    collector = TraceCollector()
    collector.attach(bus)

    # 1. Context with NO correlation_id, session_id, or task_id (Finding M)
    ctx_no_corr = PicoAdapterContext(caller_permissions=frozenset({"tools:calculate"}))
    executor = PicoOpenJarvisToolExecutor(
        context=ctx_no_corr, db=db_session, capability_registry=registry, event_bus=bus
    )
    res_ok = await executor.aexecute(
        ToolCall(id=None, name="pico_calculator", arguments=json.dumps({"expression": "9 + 1"}))
    )
    assert res_ok.success is True

    # 2. Terminal idempotency replay with the SAME ToolCall.id (Findings C & O)
    ctx_replay = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate"}),
        session_id="sess-replay",
        correlation_id="corr-replay",
    )
    exec_replay = PicoOpenJarvisToolExecutor(
        context=ctx_replay, db=db_session, capability_registry=registry, event_bus=bus
    )
    res_first = await exec_replay.aexecute(
        ToolCall(id="pair-call-1", name="pico_calculator", arguments=json.dumps({"expression": "9 + 1"}))
    )
    assert res_first.success is True
    res_replay = await exec_replay.aexecute(
        ToolCall(id="pair-call-1", name="pico_calculator", arguments=json.dumps({"expression": "9 + 1"}))
    )
    assert res_replay.success is True

    # 3. Expired deadline exit path (Finding C)
    ctx_expired = PicoAdapterContext(
        caller_permissions=frozenset({"tools:calculate"}),
        session_id="sess-expired",
        correlation_id="corr-expired",
        deadline_monotonic=time.monotonic() - 1.0,
    )
    exec_expired = PicoOpenJarvisToolExecutor(
        context=ctx_expired, db=db_session, capability_registry=registry, event_bus=bus
    )
    res_exp = await exec_expired.aexecute(
        ToolCall(id="pair-call-exp", name="pico_calculator", arguments=json.dumps({"expression": "1 + 1"}))
    )
    assert res_exp.success is False
    assert "timed out" in res_exp.content.lower()

    # 4. Authorization failure exit path (Finding C)
    ctx_unauth = PicoAdapterContext(
        caller_permissions=frozenset(),
        correlation_id="corr-unauth",
    )
    exec_unauth = PicoOpenJarvisToolExecutor(
        context=ctx_unauth, db=db_session, capability_registry=registry, event_bus=bus
    )
    res_unauth = await exec_unauth.aexecute(
        ToolCall(id="pair-call-unauth", name="pico_calculator", arguments=json.dumps({"expression": "1 + 1"}))
    )
    assert res_unauth.success is False

    bus.drain()

    starts = [e for e in bus.history if e.event_type == PicoEventType.TOOL_CALL_START]
    ends = [e for e in bus.history if e.event_type == PicoEventType.TOOL_CALL_END]
    assert len(starts) == 5
    assert len(ends) == 5
    # Every invocation has a unique span_id (even replayed ToolCall.id)
    assert len({s.span_id for s in starts}) == 5
    assert {s.span_id for s in starts} == {e.span_id for e in ends}
    # Every start/end pair shares the same correlation_id
    end_by_span = {e.span_id: e for e in ends}
    for s in starts:
        assert s.correlation_id is not None
        assert end_by_span[s.span_id].correlation_id == s.correlation_id

    # All traces completed cleanly with zero open spans
    assert collector.rejected_conflicts_count == 0
    for tr in collector.list_traces():
        assert tr.outcome != TraceOutcome.IN_PROGRESS
