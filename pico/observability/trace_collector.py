"""Privacy-preserving, bounded in-memory TraceCollector for PICO observability.

Consumes safe event metadata from ``EventBus`` and builds correlated,
immutable ``ExecutionTrace`` and ``TraceSpan`` snapshots without duplicating
PICO's authoritative ``EventLedgerRepository`` or altering execution outcomes.
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from collections import OrderedDict, deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any

from pico.core.classification import max_classification
from pico.observability.event_bus import (
    EventBus,
    PicoEvent,
    PicoEventType,
    SubscriptionHandle,
    validate_classification,
)

logger = logging.getLogger(__name__)

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_SAFE_STEP_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_TOKEN_VALIDATED_KEYS: frozenset[str] = frozenset(
    {
        "status",
        "verification_status",
        "error_type",
        "error_code",
        "outcome",
        "risk_tier",
        "reason_code",
    }
)

_TRACE_ATTRIBUTE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "capability_id",
        "status",
        "verification_status",
        "error_type",
        "error_code",
        "attempt",
        "outcome",
        "step_id",
        "step_type",
        "tool_name",
        "success",
        "duration_ms",
        "risk_tier",
        "consequential",
        "reason_code",
    }
)

MAX_ATTR_STR_LEN = 64
MAX_ATTRIBUTES_PER_SPAN = 32
MAX_CONFLICTS_RETAINED = 128

_START_EVENT_TYPES: frozenset[PicoEventType] = frozenset(
    {
        PicoEventType.EXECUTION_SUBMITTED,
        PicoEventType.EXECUTION_STARTED,
        PicoEventType.WORKFLOW_SUBMITTED,
        PicoEventType.WORKFLOW_STARTED,
        PicoEventType.WORKFLOW_STEP_STARTED,
        PicoEventType.TOOL_CALL_START,
        PicoEventType.INFERENCE_START,
    }
)

_SUCCEEDED_EVENT_TYPES: frozenset[PicoEventType] = frozenset(
    {
        PicoEventType.EXECUTION_SUCCEEDED,
        PicoEventType.WORKFLOW_SUCCEEDED,
        PicoEventType.WORKFLOW_STEP_SUCCEEDED,
        PicoEventType.INFERENCE_END,
    }
)

_FAILED_EVENT_TYPES: frozenset[PicoEventType] = frozenset(
    {
        PicoEventType.EXECUTION_FAILED,
        PicoEventType.EXECUTION_VERIFICATION_FAILED,
        PicoEventType.EXECUTION_AUTHORIZATION_DENIED,
        PicoEventType.EXECUTION_VALIDATION_FAILED,
        PicoEventType.EXECUTION_APPROVAL_DENIED,
        PicoEventType.WORKFLOW_FAILED,
        PicoEventType.WORKFLOW_STEP_FAILED,
    }
)

_CANCELLED_EVENT_TYPES: frozenset[PicoEventType] = frozenset(
    {
        PicoEventType.EXECUTION_CANCELLED,
        PicoEventType.WORKFLOW_CANCELLED,
        PicoEventType.WORKFLOW_STEP_CANCELLED,
    }
)

_TIMED_OUT_EVENT_TYPES: frozenset[PicoEventType] = frozenset(
    {
        PicoEventType.EXECUTION_TIMED_OUT,
    }
)


class TraceOutcome(str, Enum):
    """Explicit outcome states for spans and traces."""

    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


@dataclass(frozen=True, slots=True)
class TraceSpan:
    """Immutable snapshot of a correlated execution span."""

    span_id: str
    trace_id: str
    parent_span_id: str | None
    name: str
    started_at: float
    start_monotonic_ns: int
    data_classification: str = "INTERNAL"
    correlation_id: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    execution_id: str | None = None
    workflow_run_id: str | None = None
    capability_id: str | None = None
    ended_at: float | None = None
    end_monotonic_ns: int | None = None
    duration_ms: float | None = None
    outcome: TraceOutcome = TraceOutcome.IN_PROGRESS
    error_type: str | None = None
    error_code: str | None = None
    attributes: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True, slots=True)
class ExecutionTrace:
    """Immutable snapshot of a correlated ExecutionTrace and its spans."""

    trace_id: str
    started_at: float
    start_monotonic_ns: int
    data_classification: str = "INTERNAL"
    correlation_id: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    root_span_id: str | None = None
    spans: tuple[TraceSpan, ...] = ()
    ended_at: float | None = None
    end_monotonic_ns: int | None = None
    duration_ms: float | None = None
    outcome: TraceOutcome = TraceOutcome.IN_PROGRESS


@dataclass(frozen=True, slots=True)
class CorrelationConflict:
    """Structural record of a rejected correlation/span identity conflict."""

    reason_code: str
    trace_id: str | None
    correlation_id: str | None
    timestamp: float


@dataclass(slots=True)
class _MutableSpan:
    span_id: str
    trace_id: str
    parent_span_id: str | None
    name: str
    started_at: float
    start_monotonic_ns: int
    data_classification: str = "INTERNAL"
    correlation_id: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    execution_id: str | None = None
    workflow_run_id: str | None = None
    capability_id: str | None = None
    ended_at: float | None = None
    end_monotonic_ns: int | None = None
    duration_ms: float | None = None
    outcome: TraceOutcome = TraceOutcome.IN_PROGRESS
    error_type: str | None = None
    error_code: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_snapshot(self) -> TraceSpan:
        return TraceSpan(
            span_id=self.span_id,
            trace_id=self.trace_id,
            parent_span_id=self.parent_span_id,
            name=self.name,
            started_at=self.started_at,
            start_monotonic_ns=self.start_monotonic_ns,
            data_classification=self.data_classification,
            correlation_id=self.correlation_id,
            session_id=self.session_id,
            task_id=self.task_id,
            execution_id=self.execution_id,
            workflow_run_id=self.workflow_run_id,
            capability_id=self.capability_id,
            ended_at=self.ended_at,
            end_monotonic_ns=self.end_monotonic_ns,
            duration_ms=self.duration_ms,
            outcome=self.outcome,
            error_type=self.error_type,
            error_code=self.error_code,
            attributes=MappingProxyType(dict(self.attributes)),
        )


@dataclass(slots=True)
class _MutableTrace:
    trace_id: str
    started_at: float
    start_monotonic_ns: int
    data_classification: str = "INTERNAL"
    correlation_id: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    root_span_id: str | None = None
    spans: list[_MutableSpan] = field(default_factory=list)
    ended_at: float | None = None
    end_monotonic_ns: int | None = None
    duration_ms: float | None = None
    outcome: TraceOutcome = TraceOutcome.IN_PROGRESS

    def to_snapshot(self) -> ExecutionTrace:
        return ExecutionTrace(
            trace_id=self.trace_id,
            started_at=self.started_at,
            start_monotonic_ns=self.start_monotonic_ns,
            data_classification=self.data_classification,
            correlation_id=self.correlation_id,
            session_id=self.session_id,
            task_id=self.task_id,
            root_span_id=self.root_span_id,
            spans=tuple(sp.to_snapshot() for sp in self.spans),
            ended_at=self.ended_at,
            end_monotonic_ns=self.end_monotonic_ns,
            duration_ms=self.duration_ms,
            outcome=self.outcome,
        )


def _validate_safe_token(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or not _SAFE_TOKEN_RE.match(cleaned):
        return None
    return cleaned


def _validate_step_token(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or not _SAFE_STEP_TOKEN_RE.match(cleaned):
        return None
    return cleaned


def _extract_safe_attributes(
    metadata: Mapping[str, Any],
    classification: str,
) -> dict[str, Any]:
    """Extract only allowlisted, type-checked, bounded structural attributes for traces."""
    if classification in ("SENSITIVE", "SECRET"):
        return {}
    safe: dict[str, Any] = {}
    for key in _TRACE_ATTRIBUTE_ALLOWLIST:
        if key not in metadata:
            continue
        if len(safe) >= MAX_ATTRIBUTES_PER_SPAN:
            break
        val = metadata[key]
        if key in _TOKEN_VALIDATED_KEYS:
            tok = _validate_safe_token(val)
            if tok is not None:
                safe[key] = tok
            continue
        if isinstance(val, str):
            max_len = 128 if key == "step_id" else MAX_ATTR_STR_LEN
            if len(val) <= max_len:
                safe[key] = val
        elif isinstance(val, (int, float, bool)) or val is None:
            safe[key] = val
    return safe


def _span_name_for_event(event: PicoEvent) -> str:
    val = event.event_type.value
    if val.startswith("execution."):
        return f"execution:{event.capability_id}" if event.capability_id else "execution"
    if val.startswith("workflow.step_"):
        step_id = _validate_step_token(event.metadata.get("step_id"))
        return f"workflow.step:{step_id}" if step_id else "workflow.step"
    if val.startswith("workflow."):
        return "workflow"
    if event.event_type in (PicoEventType.TOOL_CALL_START, PicoEventType.TOOL_CALL_END):
        tool_name = _validate_safe_token(event.metadata.get("tool_name")) or event.capability_id
        return f"tool_call:{tool_name}" if tool_name else "tool_call"
    if event.event_type in (PicoEventType.INFERENCE_START, PicoEventType.INFERENCE_END):
        return "inference"
    return val


class TraceCollector:
    """Bounded, concurrency-safe, observational trace collector."""

    def __init__(
        self,
        *,
        max_traces: int = 256,
        max_spans_per_trace: int = 128,
        max_classification: str = "INTERNAL",
    ) -> None:
        if max_traces < 1:
            raise ValueError("max_traces must be >= 1")
        if max_spans_per_trace < 1:
            raise ValueError("max_spans_per_trace must be >= 1")
        self._max_traces = max_traces
        self._max_spans_per_trace = max_spans_per_trace
        self._max_classification = validate_classification(max_classification)

        self._lock = threading.RLock()
        self._traces: OrderedDict[str, _MutableTrace] = OrderedDict()
        self._correlation_index: dict[str, str] = {}
        self._trace_spans: dict[str, dict[str, _MutableSpan]] = {}
        self._execution_trace_map: dict[str, str] = {}
        self._conflicts: deque[CorrelationConflict] = deque(maxlen=MAX_CONFLICTS_RETAINED)
        self._bus: EventBus | None = None
        self._subscription: SubscriptionHandle | None = None
        self._attachment_generation: int = 0
        self._collector_error_count = 0
        self._dropped_traces_count = 0
        self._rejected_conflicts_count = 0

    @property
    def max_classification(self) -> str:
        return self._max_classification

    @property
    def trace_count(self) -> int:
        with self._lock:
            return len(self._traces)

    @property
    def collector_error_count(self) -> int:
        with self._lock:
            return self._collector_error_count

    @property
    def dropped_traces_count(self) -> int:
        with self._lock:
            return self._dropped_traces_count

    @property
    def rejected_conflicts_count(self) -> int:
        with self._lock:
            return self._rejected_conflicts_count

    def attach(self, bus: EventBus) -> SubscriptionHandle:
        """Subscribe this TraceCollector to an EventBus."""
        with self._lock:
            self.detach()
            self._attachment_generation += 1
            generation = self._attachment_generation

            def _bound_on_event(event: PicoEvent) -> None:
                self._on_event_for_generation(event, generation)

            handle = bus.subscribe(
                None,
                _bound_on_event,
                max_classification=self._max_classification,
            )
            self._bus = bus
            self._subscription = handle
            return handle

    def detach(self) -> None:
        """Unsubscribe from the currently attached EventBus (idempotent)."""
        with self._lock:
            self._attachment_generation += 1
            if self._bus is not None and self._subscription is not None:
                try:
                    self._bus.unsubscribe(self._subscription)
                except Exception:
                    logger.debug("TraceCollector detach failed", exc_info=True)
            self._bus = None
            self._subscription = None

    def __enter__(self) -> TraceCollector:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.detach()

    def clear(self) -> None:
        """Clear all in-memory traces, span indices, and conflict records."""
        with self._lock:
            self._traces.clear()
            self._correlation_index.clear()
            self._trace_spans.clear()
            self._execution_trace_map.clear()
            self._conflicts.clear()

    def shutdown(self) -> None:
        """Detach from EventBus and release retained traces."""
        with self._lock:
            self.detach()
            self.clear()

    def _on_event_for_generation(self, event: PicoEvent, generation: int) -> None:
        """Fail-safe EventBus observer entrypoint bound to an attachment generation."""
        if event.event_type == PicoEventType.TRACE_COMPLETE:
            return
        try:
            with self._lock:
                if generation != self._attachment_generation:
                    return
                self._process_event_locked(event)
        except Exception:
            with self._lock:
                self._collector_error_count += 1
            logger.exception(
                "TraceCollector failed while processing event %s",
                event.event_type.value,
            )

    def on_event(self, event: PicoEvent) -> None:
        """Fail-safe EventBus observer entrypoint."""
        if event.event_type == PicoEventType.TRACE_COMPLETE:
            return
        try:
            with self._lock:
                self._process_event_locked(event)
        except Exception:
            with self._lock:
                self._collector_error_count += 1
            logger.exception(
                "TraceCollector failed while processing event %s",
                event.event_type.value,
            )

    def _record_conflict_locked(
        self,
        *,
        reason_code: str,
        trace_id: str | None,
        correlation_id: str | None,
        timestamp: float,
    ) -> None:
        self._rejected_conflicts_count += 1
        self._conflicts.append(
            CorrelationConflict(
                reason_code=reason_code,
                trace_id=trace_id,
                correlation_id=correlation_id,
                timestamp=timestamp,
            )
        )

    def _trace_key_for_event(self, event: PicoEvent) -> str:
        return (
            event.correlation_id
            or event.workflow_run_id
            or event.execution_id
            or event.task_id
            or event.session_id
            or event.event_id
        )

    def _span_key_for_event(self, event: PicoEvent) -> str:
        if event.span_id:
            return event.span_id
        if event.execution_id:
            return f"exec:{event.execution_id}"
        if event.workflow_run_id and "step_id" in event.metadata:
            step_id = _validate_step_token(event.metadata.get("step_id"))
            if step_id:
                return f"wf_step:{event.workflow_run_id}:{step_id}"
        if event.workflow_run_id:
            return f"wf:{event.workflow_run_id}"
        return event.event_id

    def _resolve_parent_span_id_locked(
        self,
        event: PicoEvent,
        trace: _MutableTrace,
        span_key: str,
        trace_spans: dict[str, _MutableSpan],
    ) -> str | None:
        if event.parent_span_id:
            if event.parent_span_id in trace_spans and event.parent_span_id != span_key:
                return event.parent_span_id
            # Reject cross-trace or unknown parent span link
            other_trace_has = any(
                event.parent_span_id in spans
                for tid, spans in self._trace_spans.items()
                if tid != trace.trace_id
            )
            self._record_conflict_locked(
                reason_code=(
                    "cross_trace_parent_span"
                    if other_trace_has
                    else "unknown_parent_span"
                ),
                trace_id=trace.trace_id,
                correlation_id=event.correlation_id,
                timestamp=event.timestamp,
            )
            return None

        if event.execution_id and event.workflow_run_id:
            step_id = _validate_step_token(event.metadata.get("step_id"))
            if step_id:
                step_key = f"wf_step:{event.workflow_run_id}:{step_id}"
                if step_key in trace_spans:
                    return step_key
            wf_key = f"wf:{event.workflow_run_id}"
            if wf_key in trace_spans:
                return wf_key

        if trace.root_span_id and trace.root_span_id != span_key:
            return trace.root_span_id
        return None

    def _evict_if_needed_locked(self) -> None:
        while len(self._traces) > self._max_traces:
            evict_id: str | None = None
            for tid, tr in self._traces.items():
                if tr.outcome != TraceOutcome.IN_PROGRESS:
                    evict_id = tid
                    break
            if evict_id is None:
                evict_id = next(iter(self._traces))
            self._traces.pop(evict_id)
            self._trace_spans.pop(evict_id, None)
            self._dropped_traces_count += 1

            stale_corr = [k for k, v in self._correlation_index.items() if v == evict_id]
            for k in stale_corr:
                self._correlation_index.pop(k, None)

            stale_exec = [k for k, v in self._execution_trace_map.items() if v == evict_id]
            for k in stale_exec:
                self._execution_trace_map.pop(k, None)

    def _process_event_locked(self, event: PicoEvent) -> None:
        trace_key = self._trace_key_for_event(event)
        trace_id = self._correlation_index.get(trace_key)
        trace = self._traces.get(trace_id) if trace_id else None

        if trace is not None:
            # Fail-closed identity conflict checks on existing trace
            if (
                trace.session_id is not None
                and event.session_id is not None
                and event.session_id != trace.session_id
            ):
                self._record_conflict_locked(
                    reason_code="session_id_mismatch",
                    trace_id=trace.trace_id,
                    correlation_id=event.correlation_id,
                    timestamp=event.timestamp,
                )
                return
            if (
                trace.task_id is not None
                and event.task_id is not None
                and event.task_id != trace.task_id
            ):
                self._record_conflict_locked(
                    reason_code="task_id_mismatch",
                    trace_id=trace.trace_id,
                    correlation_id=event.correlation_id,
                    timestamp=event.timestamp,
                )
                return

        if event.execution_id is not None:
            bound_trace_id = self._execution_trace_map.get(event.execution_id)
            if bound_trace_id is not None and (trace is None or bound_trace_id != trace.trace_id):
                self._record_conflict_locked(
                    reason_code="execution_id_cross_trace_collision",
                    trace_id=trace.trace_id if trace else None,
                    correlation_id=event.correlation_id,
                    timestamp=event.timestamp,
                )
                return

        if trace is None:
            trace_id = f"trc_{uuid.uuid4().hex[:12]}"
            trace = _MutableTrace(
                trace_id=trace_id,
                started_at=event.timestamp,
                start_monotonic_ns=event.monotonic_ns,
                data_classification=event.data_classification,
                correlation_id=event.correlation_id,
                session_id=event.session_id,
                task_id=event.task_id,
            )
            self._traces[trace_id] = trace
            self._trace_spans[trace_id] = {}
            self._correlation_index[trace_key] = trace_id
            self._evict_if_needed_locked()
        else:
            self._traces.move_to_end(trace_id)
            trace.data_classification = max_classification(
                trace.data_classification,
                event.data_classification,
            )
            if trace.session_id is None and event.session_id is not None:
                trace.session_id = event.session_id
            if trace.task_id is None and event.task_id is not None:
                trace.task_id = event.task_id

        trace_spans = self._trace_spans[trace.trace_id]
        span_key = self._span_key_for_event(event)
        span = trace_spans.get(span_key)
        if span is None:
            if len(trace.spans) >= self._max_spans_per_trace:
                return
            parent_span_id = self._resolve_parent_span_id_locked(
                event, trace, span_key, trace_spans
            )
            span = _MutableSpan(
                span_id=span_key,
                trace_id=trace.trace_id,
                parent_span_id=parent_span_id,
                name=_span_name_for_event(event),
                started_at=event.timestamp,
                start_monotonic_ns=event.monotonic_ns,
                data_classification=event.data_classification,
                correlation_id=event.correlation_id,
                session_id=event.session_id,
                task_id=event.task_id,
                execution_id=event.execution_id,
                workflow_run_id=event.workflow_run_id,
                capability_id=event.capability_id,
            )
            if trace.root_span_id is None:
                trace.root_span_id = span_key
            trace.spans.append(span)
            trace_spans[span_key] = span
            if trace.outcome != TraceOutcome.IN_PROGRESS:
                trace.outcome = TraceOutcome.IN_PROGRESS
                trace.ended_at = None
                trace.end_monotonic_ns = None
                trace.duration_ms = None
            if event.execution_id is not None:
                self._execution_trace_map[event.execution_id] = trace.trace_id
        else:
            span.data_classification = max_classification(
                span.data_classification,
                event.data_classification,
            )
            if span.capability_id is None and event.capability_id is not None:
                span.capability_id = event.capability_id
            if event.execution_id is not None and (
                span.execution_id is None or span.execution_id == event.execution_id
            ):
                span.execution_id = event.execution_id
                self._execution_trace_map[event.execution_id] = trace.trace_id

        safe_attrs = _extract_safe_attributes(event.metadata, event.data_classification)
        if safe_attrs:
            remaining = MAX_ATTRIBUTES_PER_SPAN - len(span.attributes)
            for k, v in safe_attrs.items():
                if k in span.attributes:
                    span.attributes[k] = v
                elif remaining > 0:
                    span.attributes[k] = v
                    remaining -= 1

        if event.event_type in _START_EVENT_TYPES and span.outcome == TraceOutcome.IN_PROGRESS:
            return

        outcome: TraceOutcome | None = None
        if event.event_type in _SUCCEEDED_EVENT_TYPES:
            outcome = TraceOutcome.SUCCEEDED
        elif event.event_type == PicoEventType.TOOL_CALL_END:
            success = event.metadata.get("success", True)
            outcome = TraceOutcome.SUCCEEDED if success else TraceOutcome.FAILED
        elif event.event_type in _FAILED_EVENT_TYPES:
            outcome = TraceOutcome.FAILED
        elif event.event_type in _CANCELLED_EVENT_TYPES:
            outcome = TraceOutcome.CANCELLED
        elif event.event_type in _TIMED_OUT_EVENT_TYPES:
            outcome = TraceOutcome.TIMED_OUT

        if outcome is not None:
            span.outcome = outcome
            span.ended_at = event.timestamp
            span.end_monotonic_ns = event.monotonic_ns
            span.duration_ms = max(
                0.0,
                (event.monotonic_ns - span.start_monotonic_ns) / 1_000_000.0,
            )
            if outcome in (TraceOutcome.FAILED, TraceOutcome.CANCELLED, TraceOutcome.TIMED_OUT):
                span.error_type = (
                    _validate_safe_token(event.metadata.get("error_type")) or outcome.value
                )
                span.error_code = _validate_safe_token(event.metadata.get("error_code"))

            self._finalize_trace_if_complete_locked(trace)

    def _finalize_trace_if_complete_locked(self, trace: _MutableTrace) -> None:
        if not trace.spans:
            return
        if any(sp.outcome == TraceOutcome.IN_PROGRESS for sp in trace.spans):
            return
        root = next((sp for sp in trace.spans if sp.span_id == trace.root_span_id), trace.spans[-1])
        latest_end = max(
            (sp.ended_at for sp in trace.spans if sp.ended_at is not None),
            default=root.ended_at,
        )
        latest_ns = max(
            (sp.end_monotonic_ns for sp in trace.spans if sp.end_monotonic_ns is not None),
            default=root.end_monotonic_ns,
        )
        trace.ended_at = latest_end
        trace.end_monotonic_ns = latest_ns
        if latest_ns is not None:
            trace.duration_ms = max(0.0, (latest_ns - trace.start_monotonic_ns) / 1_000_000.0)
        trace.outcome = root.outcome

    def get_trace(self, trace_id: str) -> ExecutionTrace | None:
        with self._lock:
            tr = self._traces.get(trace_id)
            return tr.to_snapshot() if tr is not None else None

    def find_by_correlation_id(self, correlation_id: str) -> ExecutionTrace | None:
        with self._lock:
            trace_id = self._correlation_index.get(correlation_id)
            if trace_id is None:
                return None
            tr = self._traces.get(trace_id)
            return tr.to_snapshot() if tr is not None else None

    def list_traces(self, limit: int = 50) -> list[ExecutionTrace]:
        with self._lock:
            items = list(self._traces.values())
            if limit <= 0:
                return []
            return [tr.to_snapshot() for tr in items[-limit:]]

    def list_conflicts(self, limit: int = 50) -> list[CorrelationConflict]:
        with self._lock:
            if limit <= 0:
                return []
            return list(self._conflicts)[-limit:]


__all__ = [
    "CorrelationConflict",
    "ExecutionTrace",
    "MAX_ATTRIBUTES_PER_SPAN",
    "MAX_ATTR_STR_LEN",
    "MAX_CONFLICTS_RETAINED",
    "TraceCollector",
    "TraceOutcome",
    "TraceSpan",
]
