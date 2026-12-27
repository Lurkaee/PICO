"""Privacy-preserving, bounded in-process EventBus for PICO observability.

This module provides non-authoritative, ephemeral event distribution for
observability subscribers (such as ``TraceCollector``). PICO's durable
``EventLedgerRepository`` remains the sole authoritative execution history.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any

from pico.core.classification import VALID_CLASSIFICATIONS, classification_severity

logger = logging.getLogger(__name__)

_SENSITIVE_KEY_SUBSTRINGS: frozenset[str] = frozenset(
    {
        "password",
        "token",
        "secret",
        "api_key",
        "bearer",
        "credential",
        "authorization",
        "cookie",
        "private_key",
        "prompt",
        "raw_response",
        "messages",
        "arguments",
        "input_data",
        "output_data",
        "file_content",
        "content",
    }
)

_STRUCTURAL_SAFE_KEYS: frozenset[str] = frozenset(
    {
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

_OVERFLOW_POLICIES: frozenset[str] = frozenset({"raise", "drop_oldest", "drop_newest"})

_SAFE_STRUCTURAL_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_SAFE_STRUCTURAL_EXTENDED_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_STRUCTURAL_TOKEN_KEYS: frozenset[str] = frozenset(
    {
        "status",
        "verification_status",
        "error_type",
        "error_code",
        "outcome",
        "risk_tier",
        "reason_code",
        "step_type",
    }
)
_STRUCTURAL_EXTENDED_TOKEN_KEYS: frozenset[str] = frozenset({"step_id", "tool_name"})
_STRUCTURAL_INT_KEYS: frozenset[str] = frozenset({"attempt"})
_STRUCTURAL_FLOAT_KEYS: frozenset[str] = frozenset({"duration_ms"})
_STRUCTURAL_BOOL_KEYS: frozenset[str] = frozenset({"success", "consequential"})


def _is_valid_structural_value(key: str, value: Any) -> bool:
    """Strictly validate scalar type/format/bounds for SENSITIVE/SECRET structural metadata."""
    if value is None:
        return key in {"verification_status", "error_type", "error_code", "reason_code"}
    if key in _STRUCTURAL_TOKEN_KEYS:
        return isinstance(value, str) and bool(_SAFE_STRUCTURAL_TOKEN_RE.match(value))
    if key in _STRUCTURAL_EXTENDED_TOKEN_KEYS:
        return isinstance(value, str) and bool(_SAFE_STRUCTURAL_EXTENDED_TOKEN_RE.match(value))
    if key in _STRUCTURAL_INT_KEYS:
        return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 10_000
    if key in _STRUCTURAL_FLOAT_KEYS:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0.0
        )
    if key in _STRUCTURAL_BOOL_KEYS:
        return isinstance(value, bool)
    return False

MAX_METADATA_DEPTH = 4
MAX_METADATA_ENTRIES = 32
MAX_METADATA_KEY_LEN = 64
MAX_METADATA_STR_LEN = 512


class EventBusError(Exception):
    """Base error for EventBus operations."""


class EventBusClosedError(EventBusError):
    """Raised when publishing, enqueuing, or subscribing on a shut-down EventBus."""


class EventQueueFullError(EventBusError):
    """Raised when the bounded EventBus queue is saturated under 'raise' policy."""


class PicoEventType(str, Enum):
    """Typed event taxonomy for PICO execution, workflow, and adapter lifecycles."""

    # ToolExecutionEngine lifecycle
    EXECUTION_SUBMITTED = "execution.submitted"
    EXECUTION_IDEMPOTENT_MATCH = "execution.idempotent_match"
    EXECUTION_APPROVAL_REQUIRED = "execution.approval_required"
    EXECUTION_APPROVED = "execution.approved"
    EXECUTION_APPROVAL_DENIED = "execution.approval_denied"
    EXECUTION_AUTHORIZATION_DENIED = "execution.authorization_denied"
    EXECUTION_VALIDATION_FAILED = "execution.validation_failed"
    EXECUTION_STARTED = "execution.started"
    EXECUTION_VERIFICATION_STARTED = "execution.verification_started"
    EXECUTION_VERIFICATION_PASSED = "execution.verification_passed"
    EXECUTION_VERIFICATION_FAILED = "execution.verification_failed"
    EXECUTION_SUCCEEDED = "execution.succeeded"
    EXECUTION_FAILED = "execution.failed"
    EXECUTION_RETRY_SCHEDULED = "execution.retry_scheduled"
    EXECUTION_TIMED_OUT = "execution.timed_out"
    EXECUTION_CANCELLED = "execution.cancelled"
    EXECUTION_RECOVERED = "execution.recovered"

    # WorkflowService lifecycle
    WORKFLOW_SUBMITTED = "workflow.submitted"
    WORKFLOW_IDEMPOTENT_MATCH = "workflow.idempotent_match"
    WORKFLOW_STARTED = "workflow.started"
    WORKFLOW_SUCCEEDED = "workflow.succeeded"
    WORKFLOW_FAILED = "workflow.failed"
    WORKFLOW_CANCELLED = "workflow.cancelled"
    WORKFLOW_STEP_STARTED = "workflow.step_started"
    WORKFLOW_STEP_AWAITING_APPROVAL = "workflow.step_awaiting_approval"
    WORKFLOW_STEP_VERIFYING = "workflow.step_verifying"
    WORKFLOW_STEP_SUCCEEDED = "workflow.step_succeeded"
    WORKFLOW_STEP_FAILED = "workflow.step_failed"
    WORKFLOW_STEP_CANCELLED = "workflow.step_cancelled"
    WORKFLOW_STEP_REVIEW_REQUIRED = "workflow.step_review_required"

    # OpenJarvis-aligned observability events
    TOOL_CALL_START = "tool_call_start"
    TOOL_CALL_END = "tool_call_end"
    INFERENCE_START = "inference_start"
    INFERENCE_END = "inference_end"
    TRACE_COMPLETE = "trace_complete"


def validate_classification(classification: str | None) -> str:
    """Validate and normalize canonical data classification; fail closed on invalid labels."""
    if classification is None:
        return "INTERNAL"
    if not isinstance(classification, str):
        raise ValueError(f"Invalid data classification type: {type(classification).__name__}")
    upper = classification.strip().upper()
    if upper not in VALID_CLASSIFICATIONS:
        raise ValueError(f"Non-canonical data classification: {classification!r}")
    return upper


def _redact_and_freeze(value: Any, *, _depth: int = 0) -> Any:
    """Recursively redact sensitive keys, enforce bounds, and freeze containers."""
    if _depth > MAX_METADATA_DEPTH:
        raise ValueError(f"Event metadata exceeds maximum nesting depth ({MAX_METADATA_DEPTH}).")

    if isinstance(value, Mapping):
        if len(value) > MAX_METADATA_ENTRIES:
            raise ValueError(
                f"Event metadata mapping exceeds maximum entries ({MAX_METADATA_ENTRIES})."
            )
        frozen_dict: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            if not isinstance(raw_k, str):
                raise TypeError("Event metadata keys must be strings.")
            if len(raw_k) > MAX_METADATA_KEY_LEN:
                raise ValueError(
                    f"Event metadata key exceeds maximum length ({MAX_METADATA_KEY_LEN})."
                )
            lowered = raw_k.lower()
            if any(sub in lowered for sub in _SENSITIVE_KEY_SUBSTRINGS):
                frozen_dict[raw_k] = "[REDACTED]"
            else:
                frozen_dict[raw_k] = _redact_and_freeze(raw_v, _depth=_depth + 1)
        return MappingProxyType(frozen_dict)
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_METADATA_ENTRIES:
            raise ValueError(
                f"Event metadata sequence exceeds maximum entries ({MAX_METADATA_ENTRIES})."
            )
        return tuple(_redact_and_freeze(item, _depth=_depth + 1) for item in value)
    if isinstance(value, (set, frozenset)):
        if len(value) > MAX_METADATA_ENTRIES:
            raise ValueError(
                f"Event metadata set exceeds maximum entries ({MAX_METADATA_ENTRIES})."
            )
        return frozenset(_redact_and_freeze(item, _depth=_depth + 1) for item in value)
    if isinstance(value, str):
        if len(value) > MAX_METADATA_STR_LEN:
            raise ValueError(
                f"Event metadata string exceeds maximum length ({MAX_METADATA_STR_LEN})."
            )
        return value
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    raise TypeError(
        f"Unsupported event metadata value type: {type(value).__name__} "
        "(arbitrary objects cannot be serialized into events)."
    )


def sanitize_event_metadata(
    metadata: Mapping[str, Any] | None,
    classification: str,
) -> MappingProxyType[str, Any]:
    """Sanitize and deep-freeze event metadata according to data classification."""
    if not metadata:
        return MappingProxyType({})
    if not isinstance(metadata, Mapping):
        raise TypeError("Event metadata must be a mapping.")
    if len(metadata) > MAX_METADATA_ENTRIES:
        raise ValueError(
            f"Event metadata exceeds maximum entries ({MAX_METADATA_ENTRIES})."
        )

    if classification in ("SENSITIVE", "SECRET"):
        filtered: dict[str, Any] = {}
        for k, v in metadata.items():
            if not isinstance(k, str):
                raise TypeError("Event metadata keys must be strings.")
            if k in _STRUCTURAL_SAFE_KEYS and _is_valid_structural_value(k, v):
                filtered[k] = v
        return _redact_and_freeze(filtered)

    return _redact_and_freeze(metadata)


@dataclass(frozen=True, slots=True)
class PicoEvent:
    """Immutable, classification-tagged observability event envelope."""

    event_type: PicoEventType
    event_id: str = field(default_factory=lambda: f"pevt_{uuid.uuid4().hex[:12]}")
    timestamp: float = field(default_factory=time.time)
    monotonic_ns: int = field(default_factory=time.monotonic_ns)
    data_classification: str = "INTERNAL"
    correlation_id: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    execution_id: str | None = None
    workflow_run_id: str | None = None
    span_id: str | None = None
    parent_span_id: str | None = None
    capability_id: str | None = None
    source: str = "pico"
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.event_type, PicoEventType):
            object.__setattr__(self, "event_type", PicoEventType(self.event_type))
        norm_cls = validate_classification(self.data_classification)
        object.__setattr__(self, "data_classification", norm_cls)
        sanitized = sanitize_event_metadata(self.metadata, norm_cls)
        object.__setattr__(self, "metadata", sanitized)


EventCallback = Callable[[PicoEvent], Any]


@dataclass(frozen=True, slots=True)
class SubscriptionHandle:
    """Opaque handle returned by EventBus.subscribe() for controlled unsubscription."""

    subscription_id: str
    event_type: PicoEventType | None
    max_classification: str


@dataclass(slots=True)
class _SubscriberEntry:
    subscription_id: str
    event_type: PicoEventType | None
    callback: EventCallback
    max_classification: str
    max_severity: int


class EventBus:
    """Thread-safe, bounded, classification-aware pub/sub event bus."""

    def __init__(
        self,
        *,
        max_queue_size: int = 1024,
        overflow_policy: str = "raise",
        record_history: bool = False,
        max_history: int = 512,
    ) -> None:
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        if max_history < 1:
            raise ValueError("max_history must be >= 1")
        if overflow_policy not in _OVERFLOW_POLICIES:
            raise ValueError(
                f"overflow_policy must be one of {sorted(_OVERFLOW_POLICIES)}, got {overflow_policy!r}"
            )

        self._lock = threading.RLock()
        self._subscribers: list[_SubscriberEntry] = []
        self._queue: deque[PicoEvent] = deque()
        self._max_queue_size = max_queue_size
        self._overflow_policy = overflow_policy
        self._record_history = record_history
        self._history: deque[PicoEvent] = deque(maxlen=max_history)
        self._closing = False
        self._closed = False
        self._dropped_count = 0
        self._subscriber_error_count = 0
        self._skipped_async_in_sync_count = 0

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def is_closing(self) -> bool:
        with self._lock:
            return self._closing

    @property
    def queue_size(self) -> int:
        with self._lock:
            return len(self._queue)

    @property
    def dropped_count(self) -> int:
        with self._lock:
            return self._dropped_count

    @property
    def subscriber_error_count(self) -> int:
        with self._lock:
            return self._subscriber_error_count

    @property
    def skipped_async_in_sync_count(self) -> int:
        with self._lock:
            return self._skipped_async_in_sync_count

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    @property
    def history(self) -> tuple[PicoEvent, ...]:
        with self._lock:
            return tuple(self._history)

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def subscribe(
        self,
        event_type: PicoEventType | None,
        callback: EventCallback,
        *,
        max_classification: str = "INTERNAL",
    ) -> SubscriptionHandle:
        """Register a sync or async observer for a specific event type or all events (None)."""
        if not callable(callback):
            raise TypeError("EventBus subscriber callback must be callable.")
        if event_type is not None and not isinstance(event_type, PicoEventType):
            event_type = PicoEventType(event_type)
        norm_cls = validate_classification(max_classification)
        sev = classification_severity(norm_cls)
        sub_id = f"sub_{uuid.uuid4().hex[:12]}"

        with self._lock:
            if self._closed or self._closing:
                raise EventBusClosedError("Cannot subscribe to a closing or shut-down EventBus.")
            self._subscribers.append(
                _SubscriberEntry(
                    subscription_id=sub_id,
                    event_type=event_type,
                    callback=callback,
                    max_classification=norm_cls,
                    max_severity=sev,
                )
            )
        return SubscriptionHandle(
            subscription_id=sub_id,
            event_type=event_type,
            max_classification=norm_cls,
        )

    def unsubscribe(
        self,
        target: SubscriptionHandle | PicoEventType | None,
        callback: EventCallback | None = None,
    ) -> bool:
        """Idempotently remove a subscriber by SubscriptionHandle or (event_type, callback)."""
        with self._lock:
            before = len(self._subscribers)
            if isinstance(target, SubscriptionHandle):
                self._subscribers = [
                    s for s in self._subscribers if s.subscription_id != target.subscription_id
                ]
            else:
                if callback is None:
                    raise ValueError("callback is required when unsubscribing without a handle.")
                self._subscribers = [
                    s
                    for s in self._subscribers
                    if not (s.event_type == target and s.callback == callback)
                ]
            return len(self._subscribers) < before

    def build_event(
        self,
        event_type: PicoEventType,
        *,
        data_classification: str = "INTERNAL",
        correlation_id: str | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        execution_id: str | None = None,
        workflow_run_id: str | None = None,
        span_id: str | None = None,
        parent_span_id: str | None = None,
        capability_id: str | None = None,
        source: str = "pico",
        metadata: Mapping[str, Any] | None = None,
    ) -> PicoEvent:
        """Construct a validated, immutable PicoEvent envelope."""
        return PicoEvent(
            event_type=event_type,
            data_classification=data_classification,
            correlation_id=correlation_id,
            session_id=session_id,
            task_id=task_id,
            execution_id=execution_id,
            workflow_run_id=workflow_run_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            capability_id=capability_id,
            source=source,
            metadata=metadata if metadata is not None else MappingProxyType({}),
        )

    def _coerce_event(
        self,
        event_or_type: PicoEvent | PicoEventType,
        **kwargs: Any,
    ) -> PicoEvent:
        if isinstance(event_or_type, PicoEvent):
            if kwargs:
                raise TypeError("Cannot pass keyword fields when publishing a PicoEvent instance.")
            return event_or_type
        return self.build_event(event_or_type, **kwargs)

    def _prepare_dispatch(
        self,
        event: PicoEvent,
        *,
        allow_closing: bool = False,
    ) -> list[_SubscriberEntry]:
        event_sev = classification_severity(event.data_classification)
        with self._lock:
            if self._closed or (self._closing and not allow_closing):
                raise EventBusClosedError("Cannot publish to a closing or shut-down EventBus.")
            if self._record_history:
                self._history.append(event)
            return [
                sub
                for sub in self._subscribers
                if (sub.event_type is None or sub.event_type == event.event_type)
                and event_sev <= sub.max_severity
            ]

    def _record_subscriber_error(self, sub: _SubscriberEntry, event: PicoEvent) -> None:
        with self._lock:
            self._subscriber_error_count += 1
        logger.exception(
            "EventBus subscriber %s failed for %s",
            sub.subscription_id,
            event.event_type.value,
        )

    def _publish_event(self, event: PicoEvent, *, allow_closing: bool = False) -> PicoEvent:
        listeners = self._prepare_dispatch(event, allow_closing=allow_closing)

        for sub in listeners:
            if inspect.iscoroutinefunction(sub.callback):
                with self._lock:
                    self._skipped_async_in_sync_count += 1
                logger.warning(
                    "Skipping async subscriber %s during synchronous publish of %s",
                    sub.subscription_id,
                    event.event_type.value,
                )
                continue
            try:
                result = sub.callback(event)
                if inspect.isawaitable(result):
                    if inspect.iscoroutine(result):
                        result.close()
                    with self._lock:
                        self._skipped_async_in_sync_count += 1
                    logger.warning(
                        "Skipping awaitable returned by subscriber %s during synchronous publish of %s",
                        sub.subscription_id,
                        event.event_type.value,
                    )
            except Exception:
                self._record_subscriber_error(sub, event)

        return event

    def publish(
        self,
        event_or_type: PicoEvent | PicoEventType,
        **kwargs: Any,
    ) -> PicoEvent:
        """Synchronously dispatch an event to matching sync subscribers."""
        event = self._coerce_event(event_or_type, **kwargs)
        return self._publish_event(event)

    async def _apublish_event(self, event: PicoEvent, *, allow_closing: bool = False) -> PicoEvent:
        listeners = self._prepare_dispatch(event, allow_closing=allow_closing)

        for sub in listeners:
            try:
                if inspect.iscoroutinefunction(sub.callback):
                    await sub.callback(event)
                else:
                    result = await asyncio.to_thread(sub.callback, event)
                    if inspect.isawaitable(result):
                        await result
            except asyncio.CancelledError:
                raise
            except Exception:
                self._record_subscriber_error(sub, event)

        return event

    async def apublish(
        self,
        event_or_type: PicoEvent | PicoEventType,
        **kwargs: Any,
    ) -> PicoEvent:
        """Asynchronously dispatch an event to matching sync and async subscribers."""
        event = self._coerce_event(event_or_type, **kwargs)
        return await self._apublish_event(event)

    def enqueue(
        self,
        event_or_type: PicoEvent | PicoEventType,
        **kwargs: Any,
    ) -> PicoEvent:
        """Enqueue an event into the bounded queue with explicit saturation semantics."""
        event = self._coerce_event(event_or_type, **kwargs)
        saturated_warning: tuple[str, tuple[Any, ...]] | None = None
        should_raise = False

        with self._lock:
            if self._closed or self._closing:
                raise EventBusClosedError("Cannot enqueue on a closing or shut-down EventBus.")
            if len(self._queue) >= self._max_queue_size:
                self._dropped_count += 1
                dropped = self._dropped_count
                if self._overflow_policy == "raise":
                    should_raise = True
                    saturated_warning = (
                        "EventBus queue saturated (raise); rejected %s (total_dropped=%d)",
                        (event.event_type.value, dropped),
                    )
                elif self._overflow_policy == "drop_oldest":
                    self._queue.popleft()
                    self._queue.append(event)
                    saturated_warning = (
                        "EventBus queue saturated (drop_oldest); dropped oldest event (total_dropped=%d)",
                        (dropped,),
                    )
                else:
                    saturated_warning = (
                        "EventBus queue saturated (drop_newest); dropped %s (total_dropped=%d)",
                        (event.event_type.value, dropped),
                    )
            else:
                self._queue.append(event)

        if saturated_warning is not None:
            logger.warning(saturated_warning[0], *saturated_warning[1])
        if should_raise:
            raise EventQueueFullError(
                f"EventBus queue saturated at max_queue_size={self._max_queue_size}."
            )
        return event

    def drain(self, max_items: int | None = None) -> int:
        """Synchronously drain and dispatch queued events in FIFO order."""
        return self._drain_impl(max_items=max_items, allow_closing=False)

    def _drain_impl(self, *, max_items: int | None = None, allow_closing: bool = False) -> int:
        dispatched = 0
        while max_items is None or dispatched < max_items:
            with self._lock:
                if self._closed or (self._closing and not allow_closing) or not self._queue:
                    break
                event = self._queue.popleft()
            self._publish_event(event, allow_closing=allow_closing)
            dispatched += 1
        return dispatched

    async def adrain(self, max_items: int | None = None) -> int:
        """Asynchronously drain and dispatch queued events in FIFO order."""
        return await self._adrain_impl(max_items=max_items, allow_closing=False)

    async def _adrain_impl(
        self, *, max_items: int | None = None, allow_closing: bool = False
    ) -> int:
        dispatched = 0
        while max_items is None or dispatched < max_items:
            with self._lock:
                if self._closed or (self._closing and not allow_closing) or not self._queue:
                    break
                event = self._queue.popleft()
            await self._apublish_event(event, allow_closing=allow_closing)
            dispatched += 1
        return dispatched

    def shutdown(self, *, drain: bool = False, clear_history: bool = True) -> int:
        """Shut down the bus, optionally draining queued events first."""
        with self._lock:
            if self._closed:
                return 0
            self._closing = True
        drained = 0
        try:
            if drain:
                drained = self._drain_impl(allow_closing=True)
        finally:
            with self._lock:
                self._closed = True
                self._closing = False
                self._subscribers.clear()
                self._queue.clear()
                if clear_history:
                    self._history.clear()
        return drained

    async def ashutdown(self, *, drain: bool = False, clear_history: bool = True) -> int:
        """Async-compatible shutdown wrapper, optionally draining queued events first."""
        with self._lock:
            if self._closed:
                return 0
            self._closing = True
        drained = 0
        try:
            if drain:
                drained = await self._adrain_impl(allow_closing=True)
        finally:
            with self._lock:
                self._closed = True
                self._closing = False
                self._subscribers.clear()
                self._queue.clear()
                if clear_history:
                    self._history.clear()
        return drained


__all__ = [
    "EventBus",
    "EventBusClosedError",
    "EventBusError",
    "EventCallback",
    "EventQueueFullError",
    "MAX_METADATA_DEPTH",
    "MAX_METADATA_ENTRIES",
    "MAX_METADATA_KEY_LEN",
    "MAX_METADATA_STR_LEN",
    "PicoEvent",
    "PicoEventType",
    "SubscriptionHandle",
    "sanitize_event_metadata",
    "validate_classification",
]
