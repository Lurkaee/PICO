# OJ-PICO-01: Policy-Preserving OpenJarvis Agent/Tool Adapter

## 1. Upstream Revision & Interfaces Inspected

- **Repository**: `https://github.com/open-jarvis/OpenJarvis`
- **Inspected Commit**: `89d48f9fbe39d9913c69185a861d2e2207395f95` (Apache-2.0)
- **Inspected Files & Interfaces**:
  - `pyproject.toml`: `requires-python = ">=3.11,<3.14"` (capped below 3.14 due to transitive `datasets`/`pandas`/`numpy` wheel constraints on Windows).
  - `src/openjarvis/tools/_stubs.py`: `ToolSpec`, `BaseTool` (`tool_id`, `is_local`, `spec`, `execute(**params) -> ToolResult`, `to_openai_function()`), and `ToolExecutor` (`execute(tool_call: ToolCall) -> ToolResult`, `_BOUNDED_TOOL_RUNNER` thread pool).
  - `src/openjarvis/core/types.py`: `ToolCall(id, name, arguments)` and `ToolResult(tool_name, content, success, usage, cost_usd, latency_seconds, metadata)`.
  - `src/openjarvis/agents/_stubs.py` & `src/openjarvis/agents/orchestrator.py`: `ToolUsingAgent`, `OrchestratorAgent` (`function_calling` / `structured` modes, `before_tool_call` hook, `self._executor.execute(tc)`).

## 2. Packaging & Compatibility Decision

Installing upstream `openjarvis` directly into PICO's `requirements.txt` would break PICO's Windows Python 3.14 CI matrix (`requires-python = ">=3.11,<3.14"`) and pull a large ML/messaging dependency stack (`datasets`, `pyarrow`, `openai`, `python-telegram-bot`, `ddgs`, etc.).

Instead, OJ-PICO-01 provides thin, zero-dependency, Apache-2.0-compatible structural types in `pico/integrations/openjarvis/types.py` (`ToolSpec`, `BaseTool`, `ToolCall`, `ToolResult`) that are duck-type compatible with upstream OpenJarvis while keeping PICO's `requirements.txt` unchanged and Python 3.12–3.14 Windows packaging clean.

## 3. Sync / Async Boundary Architecture

- **Upstream behavior**: OpenJarvis `BaseTool.execute()` and `ToolExecutor.execute()` are synchronous. `ToolExecutor.execute()` dispatches `tool.execute(**params)` to a worker thread pool and does not forward `ToolCall.id` to `BaseTool.execute()`.
- **PICO behavior**: `ToolExecutionEngine.submit()` is synchronous, `ToolExecutionEngine.execute()` is `async def`, and both operate on a SQLAlchemy `Session` (not thread-safe across threads on SQLite).
- **OJ-PICO-01 boundary**:
  - **Async-native path (`PicoOpenJarvisToolExecutor.aexecute()` / `PicoCapabilityTool.aexecute()`)**: Runs directly on PICO's active `asyncio` event loop, binds `ToolCall.id` to PICO's `idempotency_key`, enforces bounded timeouts/deadlines, cancels non-terminal executions on `TimeoutError` or `CancelledError`, and re-raises `CancelledError`.
  - **Sync compatibility path (`PicoOpenJarvisToolExecutor.execute()` / `PicoCapabilityTool.execute()`)**: Refuses to run on an active `asyncio` event loop thread (`RuntimeError`) to prevent nested `asyncio.run()` or event-loop deadlocks, and requires `session_factory` (rejecting caller-owned `db` Sessions) so every worker-thread invocation opens and closes its own thread-local SQLAlchemy `Session` around `asyncio.run(...)`.

## 4. Exposed Capabilities & Security Boundaries

- **Fixed server-controlled allowlist** (`OPENJARVIS_ALLOWED_CAPABILITIES`):
  - `pico_calculator` → `core.calculator` (`RiskTier.READ_ONLY`, `consequential=False`, `required_permission="tools:calculate"`, `required_classification="PUBLIC"`)
  - `pico_validate_json` → `core.validate_json` (`RiskTier.READ_ONLY`, `consequential=False`, `required_permission="tools:validate"`, `required_classification="PUBLIC"`)
- **Deferred candidates**: `system.diagnostics`, `db.read_project`, and `db.read_task` are excluded pending per-capability metadata, permission, classification, and caller-scope review.
- **Invariants**:
  - All executions route exclusively through `ToolExecutionEngine.submit()` and `ToolExecutionEngine.execute()`; `BaseCapability.execute()` is never called directly.
  - `ToolResult(success=True, ...)` is returned only when `execution.status == "succeeded"` and `execution.verification_status == "passed"`.
  - Caller arguments cannot supply or forge `capability_id`, `caller_permissions`, `approver`, `approval_token`, `context_classification`, `data_classification`, `status`, `verification_status`, or undeclared keys.
  - Duplicate `ToolCall.id` values map to PICO's `idempotency_key` (`oj:{session_id}:{id}` or `oj:{id}`), and replayed executions are bound to the current invocation's capability ID/version, sanitized/prepared input digest, and `PicoAdapterContext.caller_permissions`.
  - Only PICO's canonical classifications (`PUBLIC`, `INTERNAL`, `SENSITIVE`, `SECRET`) are accepted by `PicoAdapterContext`; non-canonical labels are rejected fail-closed.

## 5. Known Limitations & Deferred Workstreams

- **OJ-PICO-02** (EventBus and TraceCollector integration): Deferred.
- **OJ-PICO-03** (Trace-driven learning and routing-policy adaptation): Deferred.
- **OJ-PICO-04** (Skills Manager integration with PICO procedural memory): Deferred.
- **Upstream `ToolExecutor.execute()`**: Because upstream `ToolExecutor` drops `ToolCall.id` before calling `BaseTool.execute(**params)`, callers needing `ToolCall.id`-scoped idempotency should use `PicoOpenJarvisToolExecutor` (`aexecute` / `execute`) rather than wrapping `PicoCapabilityTool` inside upstream `ToolExecutor`.
