"""PICO observability primitives: EventBus and TraceCollector."""

from pico.observability.event_bus import (
    EventBus,
    EventBusClosedError,
    EventBusError,
    EventCallback,
    EventQueueFullError,
    PicoEvent,
    PicoEventType,
    SubscriptionHandle,
    sanitize_event_metadata,
    validate_classification,
)
from pico.observability.trace_collector import (
    CorrelationConflict,
    ExecutionTrace,
    TraceCollector,
    TraceOutcome,
    TraceSpan,
)

__all__ = [
    "CorrelationConflict",
    "EventBus",
    "EventBusClosedError",
    "EventBusError",
    "EventCallback",
    "EventQueueFullError",
    "ExecutionTrace",
    "PicoEvent",
    "PicoEventType",
    "SubscriptionHandle",
    "TraceCollector",
    "TraceOutcome",
    "TraceSpan",
    "sanitize_event_metadata",
    "validate_classification",
]
