# OJ-PICO-02: Privacy-Preserving EventBus & TraceCollector Integration

## 1. Baseline & Upstream Reference

- **PICO Canonical Baseline (`origin/main`)**: `c59a50ea3fed40614f5c1ec8a55ab4ad822cf7be` (includes OJ-PICO-01 merge `bf1d52a5c7fe51d56856079dd960449f644f6f89`)
- **Feature Branch**: `feat/openjarvis-pico-02-eventbus-tracecollector`
- **Upstream OpenJarvis Repository**: `https://github.com/open-jarvis/OpenJarvis`
- **Upstream Pinned Commit**: `89d48f9fbe39d9913c69185a861d2e2207395f95` (Apache-2.0)

## 2. Upstream OpenJarvis Investigation

### Inspected Files & APIs

- `pyproject.toml`: `requires-python = ">=3.11,<3.14"`.
- `src/openjarvis/core/events.py`:
  - `EventType(str, Enum)`: 45+ event categories (`INFERENCE_START`, `INFERENCE_END`, `TOOL_CALL_START`, `TOOL_CALL_END`, `WORKFLOW_START`, `WORKFLOW_END`, etc.).
  - `Event`: `@dataclass(slots=True)` containing `event_type`, `timestamp`, and mutable `data: Dict[str, Any]`.
  - `EventBus`: Thread-safe synchronous pub/sub using `threading.Lock`, `subscribe()`, idempotent `unsubscribe()`, `publish()` (copies listener list under lock, isolates `Exception` per subscriber while letting `BaseException` propagate), optional unbounded `record_history`, and module-level singleton helpers (`get_event_bus`, `reset_event_bus`).
- `src/openjarvis/traces/collector.py` & `tests/traces/test_collector.py`:
  - `TraceCollector`: Wraps a `BaseAgent`, subscribes to `EventBus` during `agent.run()`, builds flat `TraceStep` objects (`GENERATE`, `TOOL_CALL`, `RETRIEVE`, `RESPOND`), persists to `TraceStore` (`traces.db`), and publishes `TRACE_COMPLETE`.
  - `record_response_trace()`: Best-effort helper for non-agent streaming paths.

### Mechanisms Adapted vs. Rejected

| Upstream Mechanism | Disposition | Rationale |
|---|---|---|
| Typed `EventType` enum & `Event` envelope | **Adapted (hardened)** | Clean taxonomy, but PICO requires frozen/immutable envelopes, deep-immutable metadata, and explicit `data_classification`, `correlation_id`, `session_id`, `task_id`, `execution_id`, and `span_id` fields. |
| Lock-protected listener snapshot + per-subscriber `Exception` isolation | **Adapted** | Prevents mutation-during-dispatch errors and ensures one failing observer does not starve others, while propagating `BaseException` (`KeyboardInterrupt`, `SystemExit`, `CancelledError`). |
| Unbounded `EventBus._history` & mutable `Event.data` | **Rejected** | Unbounded memory growth and cross-subscriber mutation violate PICO resource and isolation requirements. |
| `TraceCollector` wrapping `BaseAgent.run()` | **Rejected** | PICO's authoritative execution paths are `ToolExecutionEngine` and `WorkflowService`, not an agent wrapper. |
| Capturing raw prompts, model responses, messages, and tool arguments | **Rejected** | Violates PICO privacy gates (`PUBLIC`, `INTERNAL`, `SENSITIVE`, `SECRET`). |
| Single-field `_tool_start_time` / `_inference_start_time` state | **Rejected** | Not safe for concurrent or nested spans. |
| Separate `TraceStore` SQLite persistence (`traces.db`) | **Rejected** | Would duplicate PICO's authoritative `EventLedgerRepository` (`event_ledger` table). |

### Python Compatibility Constraint

OpenJarvis caps `requires-python = ">=3.11,<3.14"` because of transitive ML dependencies, whereas PICO supports Python 3.12, 3.13, and 3.14 on Windows. OJ-PICO-02 uses a zero-dependency, PICO-native implementation in `pico/observability/` using only Python standard library primitives (`asyncio`, `collections`, `dataclasses`, `enum`, `threading`, `time`, `types`, `uuid`) and existing PICO core helpers (`pico/core/classification.py`, `pico/repositories/event_ledger_repo.py`).

## 3. Audit of PICO's Existing Event Architecture

- **Event Ledger (`pico/models/event_ledger.py`, `pico/repositories/event_ledger_repo.py`)**: Durable, append-only SQLAlchemy table `event_ledger` with `execution_id`, `task_id`, `correlation_id`, `event_type`, `capability_id`, `capability_version`, `payload_json` (redacted via `redact_payload`), `data_classification`, `occurred_at`, `created_at`.
- **`ToolExecutionEngine` (`pico/services/execution_engine.py`)**: Authoritative capability submission, idempotency, permission/approval gating, execution, verification, cancellation, and recovery. Appends lifecycle events directly to `EventLedgerRepository`.
- **`WorkflowService` (`pico/workflow/service.py`)**: Orchestrates multi-step workflows, verification, and compensation, appending workflow lifecycle events to `EventLedgerRepository`.
- **Privacy Classification (`pico/core/classification.py`)**: Canonical monotonic severity lattice: `PUBLIC` (0) < `INTERNAL` (1) < `SENSITIVE` (2) < `SECRET` (3).
- **Identified Gaps**:
  1. No in-process pub/sub `EventBus` for decoupled, non-authoritative observability.
  2. No correlated span/trace collector (`TraceCollector`) linking `correlation_id`, `session_id`, `task_id`, `execution_id`, and `workflow_run_id` into parent-child diagnostic trees with monotonic durations.
  3. No classification-aware subscriber filtering or bounded in-memory trace retention.

## 4. Target Architecture

### Layer Separation

1. **Event Ledger (`EventLedgerRepository`)**: Remains the **sole authoritative, durable, append-only** execution history. No schema changes or migrations are introduced.
2. **EventBus (`pico/observability/event_bus.py`)**: In-process, ephemeral, bounded pub/sub distribution for interested observers. Never authorizes, approves, or executes capabilities.
3. **TraceCollector (`pico/observability/trace_collector.py`)**: Observational, bounded in-memory diagnostic collector building correlated `ExecutionTrace` and `TraceSpan` trees from safe event metadata. Never alters execution outcomes or policy decisions.

### Event Envelope & Taxonomy

- `PicoEventType(str, Enum)`: Execution lifecycle (`execution.*`), workflow lifecycle (`workflow.*`), and OpenJarvis-aligned tool/inference/trace events (`tool_call_start`, `tool_call_end`, `inference_start`, `inference_end`, `trace_complete`).
- `PicoEvent`: `@dataclass(frozen=True, slots=True)` with `event_id`, `event_type`, `timestamp`, `monotonic_ns`, `data_classification`, `correlation_id`, `session_id`, `task_id`, `execution_id`, `workflow_run_id`, `span_id`, `parent_span_id`, `capability_id`, `source`, and `metadata: MappingProxyType[str, Any]` (recursively frozen and redacted).

### Subscriber Lifecycle, Dispatch & Bounded Queues

- `subscribe(event_type, callback, *, max_classification="INTERNAL") -> SubscriptionHandle` (`event_type=None` subscribes to all events).
- `unsubscribe(handle_or_event_type, callback=None)` is idempotent.
- Registration/unregistration during dispatch is safe because `publish()` / `apublish()` snapshots matching subscribers under `threading.RLock`.
- Sync `publish()` dispatches to synchronous subscribers in deterministic registration order.
- Async `apublish()` dispatches to both synchronous and asynchronous subscribers in registration order, propagating `asyncio.CancelledError` cleanly.
- Bounded queue (`enqueue()` / `drain()` / `adrain()`) enforces `max_queue_size` (default `1024`) with explicit `overflow_policy` (`"raise"`, `"drop_oldest"`, `"drop_newest"`) and tracked `dropped_count` so saturation is never silent.
- `shutdown()` / `ashutdown()` marks the bus closed, clears subscriptions/history/queue, and rejects further `subscribe`/`publish`/`enqueue` calls with `EventBusClosedError`.

### Trace/Span Model & Correlation Strategy

- `ExecutionTrace` and `TraceSpan` correlate events via `trace_id` (derived from `correlation_id` or generated), `span_id`, and `parent_span_id`.
- Concurrent executions and nested spans (e.g. `workflow.run` -> `workflow.step` -> `tool.execute`) are tracked in lock-protected dictionaries keyed by `span_id` and execution/workflow keys.
- Outcomes: `in_progress`, `succeeded`, `failed`, `cancelled`, `timed_out`.
- Retention is bounded by `max_traces` (default `256`) and `max_spans_per_trace` (default `128`).

### Privacy, Isolation & Snapshot Guarantees

- Canonical classifications (`PUBLIC`, `INTERNAL`, `SENSITIVE`, `SECRET`) are enforced; invalid classification strings are rejected fail-closed (`ValueError`), and `None` defaults to `INTERNAL`.
- Classification-aware filtering: Subscribers and `TraceCollector` default to `max_classification="INTERNAL"`, preventing `SENSITIVE` or `SECRET` events from reaching lower-clearance observers.
- Payload & metadata bounds: Sensitive keys (`password`, `token`, `secret`, `api_key`, `bearer`, `credential`, `prompt`, `raw_response`, `messages`, `arguments`, `input_data`, `output_data`, `file_content`, etc.) are redacted/stripped. Metadata enforces `MAX_METADATA_DEPTH=4`, `MAX_METADATA_ENTRIES=32`, `MAX_METADATA_KEY_LEN=64`, `MAX_METADATA_STR_LEN=512`, and rejects arbitrary non-primitive objects (`TypeError`) without calling `str()`.
- Zero raw error exposure: `TraceSpan` stores only token-validated `error_type` and `error_code` (`^[A-Za-z0-9_.:/-]{1,64}$`), never raw `error_message` or exception text.
- Trace-scoped span & correlation isolation: Spans are indexed per `trace_id` (`_trace_spans[trace_id]`), cross-trace `parent_span_id` links and `execution_id` collisions are rejected fail-closed, and conflicting `session_id`/`task_id` on an existing `correlation_id` are quarantined in `CorrelationConflict` records without mutating the trace.
- Immutable snapshots: `get_trace()`, `find_by_correlation_id()`, and `list_traces()` return frozen `ExecutionTrace` / `TraceSpan` snapshots with `tuple` spans and `MappingProxyType` attributes.
- Non-blocking lifecycle hooks: `ToolExecutionEngine`, `WorkflowService`, and `PicoOpenJarvisToolExecutor` use `EventBus.enqueue()` so a blocked or slow observer cannot stall authoritative execution; owners explicitly drain via `bus.drain()` / `await bus.adrain()` or `bus.shutdown(drain=True)`.
- All processing is strictly local with zero external network transmission or cloud telemetry.

### Integration Points

- `ToolExecutionEngine` (`pico/services/execution_engine.py`): Optional `event_bus: EventBus | None = None` parameter; emits non-authoritative lifecycle events via fail-safe `_emit_bus_event()` after ledger/state transitions.
- `WorkflowService` (`pico/workflow/service.py`): Optional `event_bus: EventBus | None = None` parameter; emits workflow and step lifecycle events via fail-safe `_emit_bus_event()`.
- `PicoOpenJarvisToolExecutor` (`pico/integrations/openjarvis/adapter.py`): Optional `event_bus: EventBus | None = None` parameter; forwards `event_bus` to `ToolExecutionEngine` and emits `TOOL_CALL_START` / `TOOL_CALL_END` with privacy-safe metadata.

### Explicitly Deferred (Out of Scope)

- **OJ-PICO-03**: Trace-driven learning, automated evaluation judges, and routing-policy adaptation.
- **OJ-PICO-04**: Skills Manager and procedural-memory lifecycle integration.
- External telemetry, OpenTelemetry exporters, or cloud tracing.

## 5. Local Verification & Test Evidence

*(Note: Local checks below were run on Windows Python 3.14.7 only; Python 3.12 and 3.13 compatibility requires GitHub Actions CI verification.)*

- `python -m compileall -q pico tests tools`
- `python -m ruff check` on all changed Python files
- `git diff --check`
- `python -m pytest tests/test_eventbus_tracecollector.py -v`
- `python -m pytest tests/test_eventbus_tracecollector.py tests/test_openjarvis_adapter.py tests/test_event_ledger.py tests/test_tool_execution_engine.py tests/test_workflow_coordination.py tests/test_workflow_authorization.py tests/test_workflow_verification.py -q`
