"""Policy-preserving OpenJarvis agent/tool adapter for PICO (OJ-PICO-01).

All tool calls are routed through PICO's canonical ``ToolExecutionEngine``
(schema validation, permission enforcement, idempotency, bounded timeouts,
independent verification, output bounds, and append-only event ledger).
``BaseCapability.execute()`` is never called directly.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from pico.capabilities.base import BaseCapability, RiskTier
from pico.capabilities.registry import CapabilityRegistry
from pico.capabilities.registry import registry as default_registry
from pico.core.errors import AuthorizationError, EntityNotFoundError, ValidationError
from pico.integrations.openjarvis.types import BaseTool, ToolCall, ToolResult, ToolSpec
from pico.models.tool_execution import ToolExecution
from pico.observability.event_bus import EventBus, PicoEventType
from pico.services.execution_engine import ToolExecutionEngine, compute_input_digest

# Fixed server-controlled allowlist of safe read-only PICO capabilities.
OPENJARVIS_ALLOWED_CAPABILITIES: dict[str, str] = {
    "pico_calculator": "core.calculator",
    "pico_validate_json": "core.validate_json",
}

# PICO's canonical data classification labels (never accept/persist non-canonical labels).
CANONICAL_CLASSIFICATIONS: frozenset[str] = frozenset(
    {"PUBLIC", "INTERNAL", "SENSITIVE", "SECRET"}
)

_FORBIDDEN_CALLER_KEYS: frozenset[str] = frozenset(
    {
        "capability_id",
        "capability_version",
        "caller_permissions",
        "permissions",
        "approver",
        "approved_by",
        "approval_token",
        "authenticated_principal",
        "context_classification",
        "data_classification",
        "classification",
        "status",
        "verification_status",
        "execution_id",
        "idempotency_key",
        "_taint",
    }
)


@dataclass(frozen=True)
class PicoAdapterContext:
    """Server-derived execution context; never populated from model arguments."""

    caller_permissions: frozenset[str] = field(default_factory=frozenset)
    context_classification: str = "INTERNAL"
    task_id: str | None = None
    session_id: str | None = None
    correlation_id: str | None = None
    execution_timeout_seconds: float | None = None
    deadline_monotonic: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.caller_permissions, frozenset):
            object.__setattr__(
                self, "caller_permissions", frozenset(self.caller_permissions)
            )
        clean_task = self.task_id.strip() if self.task_id and self.task_id.strip() else None
        clean_session = (
            self.session_id.strip() if self.session_id and self.session_id.strip() else None
        )
        clean_corr = (
            self.correlation_id.strip()
            if self.correlation_id and self.correlation_id.strip()
            else None
        )
        object.__setattr__(self, "task_id", clean_task)
        object.__setattr__(self, "session_id", clean_session)
        object.__setattr__(self, "correlation_id", clean_corr)
        if self.context_classification not in CANONICAL_CLASSIFICATIONS:
            raise ValidationError(
                f"Invalid context_classification '{self.context_classification}'. "
                f"Must be one of {sorted(CANONICAL_CLASSIFICATIONS)}."
            )
        if self.execution_timeout_seconds is not None and (
            not math.isfinite(self.execution_timeout_seconds)
            or self.execution_timeout_seconds <= 0
        ):
            raise ValidationError("execution_timeout_seconds must be finite and > 0.")
        if self.deadline_monotonic is not None and not math.isfinite(
            self.deadline_monotonic
        ):
            raise ValidationError("deadline_monotonic must be finite.")


def _resolve_allowed_capability(
    tool_name: str,
    capability_registry: CapabilityRegistry,
) -> tuple[str, BaseCapability]:
    """Resolve an OpenJarvis tool name to a read-only, non-consequential PICO capability."""
    capability_id = OPENJARVIS_ALLOWED_CAPABILITIES.get(tool_name)
    if capability_id is None:
        raise EntityNotFoundError("OpenJarvisTool", tool_name)

    capability = capability_registry.get(capability_id)
    if capability.metadata.risk_tier != RiskTier.READ_ONLY or capability.metadata.consequential:
        raise AuthorizationError(
            f"Capability '{capability_id}' is not eligible for OJ-PICO-01 read-only adapter."
        )
    return capability_id, capability


def _sanitize_tool_params(
    raw_params: dict[str, Any],
    capability: BaseCapability,
) -> dict[str, Any]:
    """Reject forged policy/internal fields and undeclared keys before submit()."""
    if not isinstance(raw_params, dict):
        raise ValidationError("Tool parameters must be a JSON object.")

    for key in raw_params:
        if not isinstance(key, str):
            raise ValidationError("Tool parameter keys must be strings.")
        if key in _FORBIDDEN_CALLER_KEYS:
            raise AuthorizationError(
                f"Rejected forbidden caller-supplied policy/internal field '{key}'."
            )

    allowed_fields = set(capability.input_model.model_fields.keys())
    unexpected = sorted(set(raw_params.keys()) - allowed_fields)
    if unexpected:
        raise ValidationError(
            f"Unexpected argument(s) for '{capability.metadata.capability_id}': {unexpected}."
        )
    return dict(raw_params)


def _derive_idempotency_key(
    tool_call_id: str | None,
    context: PicoAdapterContext,
) -> str | None:
    """Bind OpenJarvis tool_call.id to a context-scoped PICO idempotency key.

    Fails closed when tool_call_id is provided without a server-derived
    session_id or task_id so unrelated invocations can never share a global key.
    """
    if not tool_call_id or not tool_call_id.strip():
        return None
    if not context.session_id and not context.task_id:
        raise ValidationError(
            "Cannot scope idempotent tool_call_id without a non-empty server-derived "
            "session_id or task_id."
        )
    clean_id = tool_call_id.strip()
    scope_payload = json.dumps(
        {
            "session_id": context.session_id,
            "task_id": context.task_id,
            "classification": context.context_classification,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    scope_hash = hashlib.sha256(scope_payload.encode("utf-8")).hexdigest()[:24]
    call_hash = hashlib.sha256(clean_id.encode("utf-8")).hexdigest()[:32]
    return f"oj:{scope_hash}:{call_hash}"


def _compute_effective_timeout(
    capability: BaseCapability,
    context: PicoAdapterContext,
) -> float:
    """Compute strictly positive timeout bounded by capability and remaining deadline."""
    candidates: list[float] = [float(capability.metadata.timeout_seconds)]
    if context.execution_timeout_seconds is not None:
        candidates.append(float(context.execution_timeout_seconds))
    if context.deadline_monotonic is not None:
        remaining = context.deadline_monotonic - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError("Adapter execution deadline already expired.")
        candidates.append(remaining)
    return min(candidates)


def _execution_to_tool_result(
    tool_name: str,
    execution: ToolExecution,
    *,
    latency_seconds: float,
) -> ToolResult:
    """Map a terminal PICO ToolExecution to an OpenJarvis ToolResult."""
    meta = {
        "pico_execution_id": execution.id,
        "pico_capability_id": execution.capability_id,
        "pico_status": execution.status,
        "pico_verification_status": execution.verification_status,
        "pico_data_classification": execution.data_classification,
    }
    if execution.status == "succeeded" and execution.verification_status == "passed":
        content = json.dumps(execution.output_json or {}, sort_keys=True)
        return ToolResult(
            tool_name=tool_name,
            content=content,
            success=True,
            latency_seconds=latency_seconds,
            metadata=meta,
        )

    err = execution.error_message or (
        f"Execution ended in status '{execution.status}' "
        f"(verification='{execution.verification_status}')."
    )
    return ToolResult(
        tool_name=tool_name,
        content=err,
        success=False,
        latency_seconds=latency_seconds,
        metadata=meta,
    )


def _cancel_non_terminal_execution(
    engine: ToolExecutionEngine,
    execution_id: str,
    *,
    reason: str,
    correlation_id: str | None,
    terminal_status: str = "cancelled",
) -> None:
    """Best-effort cancellation of a queued or in-flight PICO execution."""
    current = engine.exec_repo.get_by_id(execution_id)
    if current is None:
        return
    if current.status in ("queued", "awaiting_approval", "retry_scheduled"):
        engine.cancel(execution_id, reason=reason, correlation_id=correlation_id)
    elif current.status in ("running", "verifying"):
        engine.exec_repo.update_status(
            execution_id,
            status=terminal_status,
            error_message=reason,
        )
        engine.ledger_repo.append(
            event_type="cancelled" if terminal_status == "cancelled" else "timed_out",
            execution_id=current.id,
            task_id=current.task_id,
            correlation_id=correlation_id,
            capability_id=current.capability_id,
            payload_json={"reason": reason},
            data_classification=current.data_classification,
        )


def _verify_replay_binding(
    *,
    capability: BaseCapability,
    prepared_input: dict[str, Any],
    execution: ToolExecution,
    context: PicoAdapterContext,
) -> None:
    """Ensure a submitted/replayed execution matches the current trusted context and request."""
    required_perm = capability.metadata.required_permission
    if required_perm and required_perm not in context.caller_permissions:
        raise AuthorizationError(
            f"Unauthorized: Caller lacks required permission '{required_perm}' "
            f"for capability '{capability.metadata.capability_id}'."
        )
    if execution.session_id != context.session_id:
        raise ValidationError(
            f"Idempotency replay mismatch: existing execution '{execution.id}' belongs to "
            f"session '{execution.session_id}', not '{context.session_id}'."
        )
    if execution.task_id != context.task_id:
        raise ValidationError(
            f"Idempotency replay mismatch: existing execution '{execution.id}' belongs to "
            f"task '{execution.task_id}', not '{context.task_id}'."
        )
    if execution.data_classification != context.context_classification:
        raise ValidationError(
            f"Idempotency replay mismatch: existing execution '{execution.id}' has "
            f"classification '{execution.data_classification}', not "
            f"'{context.context_classification}'."
        )
    if (
        execution.capability_id != capability.metadata.capability_id
        or execution.capability_version != capability.metadata.version
    ):
        raise ValidationError(
            f"Idempotency replay mismatch: existing execution '{execution.id}' is bound to "
            f"'{execution.capability_id}@{execution.capability_version}', not "
            f"'{capability.metadata.capability_id}@{capability.metadata.version}'."
        )
    expected_digest = compute_input_digest(prepared_input)
    if execution.input_digest != expected_digest:
        raise ValidationError(
            f"Idempotency replay mismatch: input digest for tool_call_id does not match "
            f"existing execution '{execution.id}'."
        )


def _emit_adapter_bus_event(
    event_bus: EventBus | None,
    event_type: PicoEventType,
    *,
    context: PicoAdapterContext,
    span_id: str,
    correlation_id: str | None = None,
    capability_id: str | None = None,
    execution_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    if event_bus is None:
        return
    try:
        event_bus.enqueue(
            event_type,
            data_classification=context.context_classification,
            correlation_id=correlation_id if correlation_id is not None else context.correlation_id,
            session_id=context.session_id,
            task_id=context.task_id,
            execution_id=execution_id,
            span_id=span_id,
            capability_id=capability_id,
            source="openjarvis_adapter",
            metadata=metadata,
        )
    except Exception:
        pass


async def _execute_via_engine(
    *,
    tool_name: str,
    raw_params: dict[str, Any],
    tool_call_id: str | None,
    db: Session,
    context: PicoAdapterContext,
    capability_registry: CapabilityRegistry,
    event_bus: EventBus | None = None,
) -> ToolResult:
    """Validate, submit, and execute an allowlisted tool call via ToolExecutionEngine."""
    t0 = time.perf_counter()
    span_id = f"oj_{uuid.uuid4().hex[:12]}"
    obs_correlation_id = context.correlation_id or f"oj_corr_{uuid.uuid4().hex[:12]}"
    capability_id: str | None = None
    end_emitted = False

    def _emit_end(
        *,
        execution_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        nonlocal end_emitted
        if end_emitted:
            return
        end_emitted = True
        _emit_adapter_bus_event(
            event_bus,
            PicoEventType.TOOL_CALL_END,
            context=context,
            span_id=span_id,
            correlation_id=obs_correlation_id,
            capability_id=capability_id,
            execution_id=execution_id,
            metadata=metadata,
        )

    _emit_adapter_bus_event(
        event_bus,
        PicoEventType.TOOL_CALL_START,
        context=context,
        span_id=span_id,
        correlation_id=obs_correlation_id,
        metadata={"tool_name": tool_name},
    )
    try:
        try:
            capability_id, capability = _resolve_allowed_capability(
                tool_name, capability_registry
            )
            sanitized_params = _sanitize_tool_params(raw_params, capability)
            required_perm = capability.metadata.required_permission
            if required_perm and required_perm not in context.caller_permissions:
                raise AuthorizationError(
                    f"Unauthorized: Caller lacks required permission '{required_perm}' "
                    f"for capability '{capability_id}'."
                )
            prepared_input = capability.prepare_input(dict(sanitized_params), db=db)
            capability.input_model.model_validate(prepared_input)
            idempotency_key = _derive_idempotency_key(tool_call_id, context)
        except (EntityNotFoundError, AuthorizationError, ValidationError) as exc:
            _emit_end(
                metadata={
                    "tool_name": tool_name,
                    "success": False,
                    "error_type": type(exc).__name__,
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                },
            )
            return ToolResult(
                tool_name=tool_name,
                content=str(exc),
                success=False,
                latency_seconds=time.perf_counter() - t0,
            )
        except Exception as exc:
            _emit_end(
                metadata={
                    "tool_name": tool_name,
                    "success": False,
                    "error_type": type(exc).__name__,
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                },
            )
            return ToolResult(
                tool_name=tool_name,
                content=f"Invalid input for capability '{capability_id}': {exc}",
                success=False,
                latency_seconds=time.perf_counter() - t0,
            )

        engine = ToolExecutionEngine(
            db=db, capability_registry=capability_registry, event_bus=event_bus
        )

        try:
            execution = engine.submit(
                capability_id=capability_id,
                input_data=sanitized_params,
                capability_version=capability.metadata.version,
                task_id=context.task_id,
                session_id=context.session_id,
                idempotency_key=idempotency_key,
                caller_permissions=set(context.caller_permissions),
                context_classification=context.context_classification,
                correlation_id=obs_correlation_id,
                metadata={
                    "adapter": "oj-pico-01",
                    "openjarvis_tool_name": tool_name,
                    "openjarvis_tool_call_id": tool_call_id,
                },
            )
            _verify_replay_binding(
                capability=capability,
                prepared_input=prepared_input,
                execution=execution,
                context=context,
            )
        except (AuthorizationError, ValidationError, EntityNotFoundError) as exc:
            _emit_end(
                metadata={
                    "tool_name": tool_name,
                    "success": False,
                    "error_type": type(exc).__name__,
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                },
            )
            return ToolResult(
                tool_name=tool_name,
                content=str(exc),
                success=False,
                latency_seconds=time.perf_counter() - t0,
            )

        if execution.status in ("succeeded", "failed", "timed_out", "verification_failed", "cancelled"):
            tool_result = _execution_to_tool_result(
                tool_name, execution, latency_seconds=time.perf_counter() - t0
            )
            replay_exec_id = execution.id if context.correlation_id is not None else None
            _emit_end(
                execution_id=replay_exec_id,
                metadata={
                    "tool_name": tool_name,
                    "success": tool_result.success,
                    "status": execution.status,
                    "verification_status": execution.verification_status,
                    "duration_ms": round(tool_result.latency_seconds * 1000.0, 3),
                },
            )
            return tool_result

        if execution.status == "awaiting_approval":
            _emit_end(
                execution_id=execution.id,
                metadata={
                    "tool_name": tool_name,
                    "success": False,
                    "status": execution.status,
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                },
            )
            return ToolResult(
                tool_name=tool_name,
                content=f"Execution '{execution.id}' requires approval and cannot auto-execute.",
                success=False,
                latency_seconds=time.perf_counter() - t0,
                metadata={"pico_execution_id": execution.id, "pico_status": execution.status},
            )

        try:
            effective_timeout = _compute_effective_timeout(capability, context)
            terminal = await asyncio.wait_for(
                engine.execute(
                    execution.id,
                    caller_permissions=set(context.caller_permissions),
                    correlation_id=obs_correlation_id,
                ),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            _cancel_non_terminal_execution(
                engine,
                execution.id,
                reason=f"OpenJarvis adapter timed out waiting for '{capability_id}'.",
                correlation_id=obs_correlation_id,
                terminal_status="timed_out",
            )
            _emit_end(
                execution_id=execution.id,
                metadata={
                    "tool_name": tool_name,
                    "success": False,
                    "status": "timed_out",
                    "error_type": "TimeoutError",
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                },
            )
            return ToolResult(
                tool_name=tool_name,
                content=f"Tool '{tool_name}' timed out before completing PICO execution.",
                success=False,
                latency_seconds=time.perf_counter() - t0,
                metadata={"pico_execution_id": execution.id, "pico_status": "timed_out"},
            )
        except asyncio.CancelledError:
            _cancel_non_terminal_execution(
                engine,
                execution.id,
                reason=f"OpenJarvis adapter execution cancelled for '{capability_id}'.",
                correlation_id=obs_correlation_id,
                terminal_status="cancelled",
            )
            _emit_end(
                execution_id=execution.id,
                metadata={
                    "tool_name": tool_name,
                    "success": False,
                    "status": "cancelled",
                    "error_type": "CancelledError",
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                },
            )
            raise
        except (AuthorizationError, ValidationError, EntityNotFoundError) as exc:
            _emit_end(
                execution_id=execution.id,
                metadata={
                    "tool_name": tool_name,
                    "success": False,
                    "error_type": type(exc).__name__,
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                },
            )
            return ToolResult(
                tool_name=tool_name,
                content=str(exc),
                success=False,
                latency_seconds=time.perf_counter() - t0,
                metadata={"pico_execution_id": execution.id},
            )

        tool_result = _execution_to_tool_result(
            tool_name, terminal, latency_seconds=time.perf_counter() - t0
        )
        _emit_end(
            execution_id=terminal.id,
            metadata={
                "tool_name": tool_name,
                "success": tool_result.success,
                "status": terminal.status,
                "verification_status": terminal.verification_status,
                "duration_ms": round(tool_result.latency_seconds * 1000.0, 3),
            },
        )
        return tool_result
    finally:
        if not end_emitted:
            _emit_end(
                metadata={
                    "tool_name": tool_name,
                    "success": False,
                    "error_type": "UnexpectedError",
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                },
            )


def _assert_no_running_loop(caller: str) -> None:
    """Fail closed if synchronous execute() is invoked on an active event-loop thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError(
        f"Cannot call synchronous {caller}() on an active asyncio event loop; "
        "await aexecute() or run on a worker thread with session_factory."
    )


def _require_session_factory(
    session_factory: Callable[[], Session] | None,
    caller: str,
) -> Callable[[], Session]:
    """Require an isolated session_factory for synchronous worker-thread execution."""
    if session_factory is None:
        raise ValidationError(
            f"Synchronous {caller}() requires session_factory so each thread owns an "
            "isolated SQLAlchemy Session; caller-owned db Session is only supported "
            "for async aexecute()."
        )
    return session_factory


class PicoCapabilityTool(BaseTool):
    """OpenJarvis BaseTool adapter backed by a single allowlisted PICO capability."""

    is_local: bool = True

    def __init__(
        self,
        *,
        tool_name: str,
        context: PicoAdapterContext,
        db: Session | None = None,
        session_factory: Callable[[], Session] | None = None,
        capability_registry: CapabilityRegistry | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        if db is None and session_factory is None:
            raise ValidationError("Either db or session_factory must be provided.")
        self._registry = capability_registry or default_registry
        capability_id, capability = _resolve_allowed_capability(tool_name, self._registry)
        self.tool_id = tool_name
        self._tool_name = tool_name
        self._capability_id = capability_id
        self._capability = capability
        self._context = context
        self._db = db
        self._session_factory = session_factory
        self._event_bus = event_bus

    @property
    def context(self) -> PicoAdapterContext:
        """Immutable server-derived context bound to this tool."""
        return self._context

    @property
    def spec(self) -> ToolSpec:
        meta = self._capability.metadata
        req_caps = [meta.required_permission] if meta.required_permission else []
        return ToolSpec(
            name=self._tool_name,
            description=meta.description,
            parameters=self._capability.input_model.model_json_schema(),
            category="pico_read_only",
            requires_confirmation=False,
            timeout_seconds=meta.timeout_seconds,
            required_capabilities=req_caps,
            metadata={
                "pico_capability_id": meta.capability_id,
                "pico_version": meta.version,
                "risk_tier": meta.risk_tier.value,
            },
        )

    async def aexecute(self, **params: Any) -> ToolResult:
        """Asynchronously execute this tool through PICO's ToolExecutionEngine."""
        if self._session_factory is not None:
            with self._session_factory() as db:
                return await _execute_via_engine(
                    tool_name=self._tool_name,
                    raw_params=params,
                    tool_call_id=None,
                    db=db,
                    context=self._context,
                    capability_registry=self._registry,
                    event_bus=self._event_bus,
                )
        assert self._db is not None
        return await _execute_via_engine(
            tool_name=self._tool_name,
            raw_params=params,
            tool_call_id=None,
            db=self._db,
            context=self._context,
            capability_registry=self._registry,
            event_bus=self._event_bus,
        )

    def execute(self, **params: Any) -> ToolResult:
        """Synchronous OpenJarvis BaseTool entrypoint for non-event-loop threads."""
        _assert_no_running_loop("PicoCapabilityTool.execute")
        factory = _require_session_factory(
            self._session_factory, "PicoCapabilityTool.execute"
        )

        async def _run_with_owned_session() -> ToolResult:
            with factory() as db:
                return await _execute_via_engine(
                    tool_name=self._tool_name,
                    raw_params=params,
                    tool_call_id=None,
                    db=db,
                    context=self._context,
                    capability_registry=self._registry,
                    event_bus=self._event_bus,
                )

        return asyncio.run(_run_with_owned_session())


class PicoOpenJarvisToolExecutor:
    """Policy-preserving OpenJarvis ToolExecutor adapter backed by PICO's engine."""

    def __init__(
        self,
        *,
        context: PicoAdapterContext,
        db: Session | None = None,
        session_factory: Callable[[], Session] | None = None,
        capability_registry: CapabilityRegistry | None = None,
        allowed_tools: Iterable[str] | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        if db is None and session_factory is None:
            raise ValidationError("Either db or session_factory must be provided.")
        self._registry = capability_registry or default_registry
        self._context = context
        self._db = db
        self._session_factory = session_factory
        self._event_bus = event_bus
        self._bound_agent: Any = None

        selected_names = (
            list(allowed_tools)
            if allowed_tools is not None
            else list(OPENJARVIS_ALLOWED_CAPABILITIES.keys())
        )
        self._tools: dict[str, PicoCapabilityTool] = {}
        for name in selected_names:
            self._tools[name] = PicoCapabilityTool(
                tool_name=name,
                context=context,
                db=db,
                session_factory=session_factory,
                capability_registry=self._registry,
                event_bus=event_bus,
            )

    @property
    def context(self) -> PicoAdapterContext:
        """Immutable server-derived context bound to this executor."""
        return self._context

    @property
    def tools(self) -> list[PicoCapabilityTool]:
        return list(self._tools.values())

    def begin_session(self, content: list[str] | None = None) -> None:
        """OpenJarvis ToolExecutor session-boundary hook (no-op; PICO governs state)."""
        return None

    def get_openai_tools(self) -> list[dict[str, Any]]:
        """Return allowlisted tools in OpenAI function-calling format."""
        return [tool.to_openai_function() for tool in self._tools.values()]

    def openai_tools(self) -> list[dict[str, Any]]:
        """Alias for ``get_openai_tools()``."""
        return self.get_openai_tools()

    @staticmethod
    def _parse_arguments(tool_call: ToolCall) -> dict[str, Any]:
        if not tool_call.arguments:
            return {}
        parsed = json.loads(tool_call.arguments)
        if not isinstance(parsed, dict):
            raise ValidationError(
                f"Invalid arguments: expected a JSON object, got {type(parsed).__name__}."
            )
        return parsed

    def _validate_and_parse_call(
        self, tool_call: ToolCall
    ) -> tuple[dict[str, Any] | None, ToolResult | None]:
        if tool_call.name not in self._tools:
            return None, ToolResult(
                tool_name=tool_call.name,
                content=f"Unknown or disallowed tool: {tool_call.name}",
                success=False,
            )
        try:
            return self._parse_arguments(tool_call), None
        except (json.JSONDecodeError, ValidationError, TypeError) as exc:
            return None, ToolResult(
                tool_name=tool_call.name,
                content=f"Invalid arguments JSON: {exc}",
                success=False,
            )

    async def aexecute(self, tool_call: ToolCall) -> ToolResult:
        """Execute an OpenJarvis ToolCall asynchronously on PICO's event loop."""
        params, err_result = self._validate_and_parse_call(tool_call)
        if err_result is not None:
            return err_result
        assert params is not None

        if self._session_factory is not None:
            with self._session_factory() as db:
                return await _execute_via_engine(
                    tool_name=tool_call.name,
                    raw_params=params,
                    tool_call_id=tool_call.id,
                    db=db,
                    context=self._context,
                    capability_registry=self._registry,
                    event_bus=self._event_bus,
                )
        assert self._db is not None
        return await _execute_via_engine(
            tool_name=tool_call.name,
            raw_params=params,
            tool_call_id=tool_call.id,
            db=self._db,
            context=self._context,
            capability_registry=self._registry,
            event_bus=self._event_bus,
        )

    def execute(self, tool_call: ToolCall) -> ToolResult:
        """Execute an OpenJarvis ToolCall synchronously from a worker/CLI thread."""
        _assert_no_running_loop("PicoOpenJarvisToolExecutor.execute")
        factory = _require_session_factory(
            self._session_factory, "PicoOpenJarvisToolExecutor.execute"
        )
        params, err_result = self._validate_and_parse_call(tool_call)
        if err_result is not None:
            return err_result
        assert params is not None

        async def _run_with_owned_session() -> ToolResult:
            with factory() as db:
                return await _execute_via_engine(
                    tool_name=tool_call.name,
                    raw_params=params,
                    tool_call_id=tool_call.id,
                    db=db,
                    context=self._context,
                    capability_registry=self._registry,
                    event_bus=self._event_bus,
                )

        return asyncio.run(_run_with_owned_session())


def build_openjarvis_tools(
    *,
    context: PicoAdapterContext,
    db: Session | None = None,
    session_factory: Callable[[], Session] | None = None,
    capability_registry: CapabilityRegistry | None = None,
    allowed_tools: Iterable[str] | None = None,
) -> list[PicoCapabilityTool]:
    """Build the allowlisted OpenJarvis-compatible tool list for PICO."""
    executor = PicoOpenJarvisToolExecutor(
        context=context,
        db=db,
        session_factory=session_factory,
        capability_registry=capability_registry,
        allowed_tools=allowed_tools,
    )
    return executor.tools


def bind_pico_executor_to_agent(
    agent: Any,
    executor: PicoOpenJarvisToolExecutor,
) -> Any:
    """Bind a ``PicoOpenJarvisToolExecutor`` into an OpenJarvis ToolUsingAgent before use.

    Upstream ``ToolUsingAgent.__init__()`` constructs its own ``ToolExecutor``
    without an injection parameter, and upstream ``ToolExecutor.execute()``
    drops ``ToolCall.id``. This helper must be called at agent construction /
    startup time before the agent is published or invoked by any request. It
    validates ``executor``'s runtime type and the agent's structural contract,
    rejects repeated binding, fails closed if the host agent's existing
    executor has active middleware policies that OJ-PICO-01 does not inherit,
    and replaces ``_tools`` and ``_executor``.
    """
    if not isinstance(executor, PicoOpenJarvisToolExecutor):
        raise ValidationError(
            "executor must be a PicoOpenJarvisToolExecutor instance; "
            f"got {type(executor).__name__}."
        )
    if executor._bound_agent is not None:
        raise ValidationError(
            "PicoOpenJarvisToolExecutor is already bound to an agent instance; "
            "create a fresh executor per agent and request context."
        )
    if not hasattr(agent, "_executor") or not hasattr(agent, "_tools") or not callable(
        getattr(agent, "run", None)
    ):
        raise ValidationError(
            "Agent does not satisfy the OpenJarvis ToolUsingAgent contract "
            "(requires '_executor', '_tools', and callable 'run')."
        )

    existing_exec = getattr(agent, "_executor", None)
    if isinstance(existing_exec, PicoOpenJarvisToolExecutor) or getattr(
        agent, "_pico_executor_bound", False
    ):
        raise ValidationError(
            "Agent is already bound to a PicoOpenJarvisToolExecutor; "
            "construct a fresh agent instance instead of rebinding."
        )
    if existing_exec is not None:
        unsupported_policies = [
            name
            for name in (
                "_capability_policy",
                "_rate_limiter",
                "_boundary_guard",
                "_confirm_callback",
            )
            if getattr(existing_exec, name, None) is not None
        ]
        if unsupported_policies:
            raise AuthorizationError(
                "Cannot bind PicoOpenJarvisToolExecutor: host agent executor has active "
                f"middleware policy {unsupported_policies} that would be bypassed."
            )

    agent._tools = list(executor.tools)
    agent._executor = executor
    agent._pico_executor_bound = True
    executor._bound_agent = agent
    return agent
