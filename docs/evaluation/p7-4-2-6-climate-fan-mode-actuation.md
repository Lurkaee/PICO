# P7.4.2.6 — Allowlisted Home Assistant Climate Fan-Mode Actuation

## 1. Milestone & Scope

Milestone **P7.4.2.6** adds explicitly allowlisted, approval-gated Home Assistant climate fan-mode switching (`climate.set_fan_mode`) on top of the Stage D climate awareness and actuation architecture established through P7.4.2.5 (`PR #143`, `22e5971`).

- **Read-only planning**: `HomeAssistantClimateService.assess_fan_mode_feasibility` (`pico/homeassistant/climate.py`) inspects server allowlists and performs a single read-only `GET /api/states/{entity_id}` check via `HomeAssistantClient`, returning a typed `ClimateFanModePlan` (`is_mutation_performed=False`, `physical_device_connectivity_claimed=False`).
- **Precondition, dispatch & verification boundary**: `validate_climate_fan_mode_actuation_preconditions` and `HomeAssistantClimateActuationService.{create_fan_mode_plan, dispatch_fan_mode_actuation, verify_fan_mode_state}` (`pico/homeassistant/actuation.py`) enforce all independent safety gates, `ClimateEntityFeature.FAN_MODE = 8`, fresh pre-dispatch verification, single-shot REST dispatch (`POST /api/services/climate/set_fan_mode`), and independent read-after-write verification.
- **Capability & Approval Engine integration**: `HomeAssistantClimateFanModeActuationCapability` (`homeassistant.allowlisted_climate_fan_mode_actuate`, `pico/capabilities/homeassistant/ha_actuation.py`) runs exclusively through `ToolExecutionEngine` (`pico/services/execution_engine.py`), enforcing `RiskTier.HIGH`, `consequential=True`, `idempotent=False`, `max_retries=0`, and `homeassistant:actuate` permission.
- **Cross-process entity dispatch serialization**: `HomeAssistantEntityDispatchLock` (`pico/models/ha_dispatch_lock.py`, table `ha_entity_dispatch_locks` added via Alembic migration `d4e5f6a7b8c9_add_ha_entity_dispatch_locks_table.py`) and `HomeAssistantDispatchLockRepository` (`pico/repositories/ha_dispatch_lock_repo.py`) serialize concurrent dispatches per `climate.*` entity across processes, transition preflight `held` locks to non-reclaimable `dispatching` before `POST`, revalidate fresh authoritative state while locked, and preserve `uncertain_hold` fail-closed on ambiguous dispatch timeouts/errors until either the owning execution's independent read-back succeeds (`reconcile_uncertain_hold(..., owner_token=lock_token)`) or an operator runs the supported reconciliation endpoint `POST /api/homeassistant/climate/fan-mode/reconcile-hold` (requiring `X-Pico-Approval-Token`, `confirm_no_pending_request=true`, and a live read-only Home Assistant state check).
- **REST API**: `pico/api/homeassistant.py` exposes:
  - `POST /api/homeassistant/climate/fan-mode/plan`
  - `POST /api/homeassistant/climate/fan-mode/propose`
  - `GET /api/homeassistant/climate/fan-mode/execution/{execution_id}`
  - `POST /api/homeassistant/climate/fan-mode/reconcile-hold`

## 2. Authoritative Home Assistant Contract & Configuration Defaults

| Setting / Contract | Default / Value | Description |
| --- | --- | --- |
| `HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED` | `False` | Dedicated feature gate for climate fan-mode actuation. |
| `HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST` | `"{}"` | Strict JSON object mapping exact `climate.*` entity IDs to non-empty lists of permitted fan-mode strings. |
| Feature flag | `ClimateEntityFeature.FAN_MODE = 8` | Parsed strictly as non-boolean integer bitmask (`validate_fan_mode_supported_features`). |
| State attributes | `fan_mode`, `fan_modes` | Authoritative current mode and integration-defined supported modes (no hardcoded universal list). |
| Service & payload | `POST /api/services/climate/set_fan_mode` | Exact JSON body `{"entity_id": "<entity>", "fan_mode": "<mode>"}`. |

## 3. Security, Approval & Replay Boundaries

- All parent gates (`HOME_ASSISTANT_ENABLED`, `HOME_ASSISTANT_ACCESS_TOKEN`, `HOME_ASSISTANT_ACTUATION_ENABLED`, `HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED`, `HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED`), `HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED`, `APPROVAL_SECRET_TOKEN`, and `homeassistant:actuate` are enforced fail-closed.
- `HomeAssistantClimateFanModeActuationInput` uses `ConfigDict(extra="forbid")` and forbids caller-supplied snapshot/allowlist fields.
- `POST /api/homeassistant/climate/fan-mode/propose` binds server-observed `expected_current_fan_mode`, `expected_fan_modes`, `expected_supported_features`, and `expected_fan_mode_allowlist_digest` via `trusted_climate_fan_mode_snapshot`.
- `ToolExecutionEngine` enforces the central pre-claim `APPROVAL_SECRET_TOKEN` gate, triple-digest verification, database-level atomic `claim_for_execution`, and single-transaction `invalidate_queued_approval_atomically` on post-approval policy drift.
- `homeassistant.allowlisted_climate_fan_mode_actuate` is excluded from workflow synthesis (`DEDICATED_ONLY_WORKFLOW_EXCLUDED_CAPABILITIES`), rejected by `validate_workflow_graph`, and rejected by generic `/api/tools/executions`.
- **Authoritative home-assistant URL & attribute hardening**: `HomeAssistantClient._validate_and_sanitize_url` rejects path-prefixed base URLs so read and write clients share one canonical origin; `sanitize_entity_attributes` prioritizes critical climate capability keys (`supported_features`, `fan_modes`, `fan_mode`, etc.) within the 12-key / 1024-byte bounds; `validate_fan_mode_value` permits legitimate internal-space mode names (e.g., `"medium low"`, `"medium high"`), rejects leading/trailing whitespace, control characters, wildcards, and reserved state sentinels (`unknown`, `unavailable`, `unreachable`), and bounds mode name length (`64` chars / `128` UTF-8 bytes).
- **Bounded verification & output budgets**: `Settings` and `verify_fan_mode_state()` reject non-finite (`NaN`, `±inf`), boolean, or non-positive verification timeouts/intervals; pre-dispatch worst-case envelope checks and post-verification `ToolExecutionEngine` output-size checks enforce `max_output_bytes`; verifier exceptions finalize nested `output_json` (`success=False`, `verification_status="failed"`, `physical_device_connectivity_claimed=False`).
- Dispatch enforces `follow_redirects=False` on the `POST` call itself, strict `2xx` acceptance (`401`/`403` `AuthorizationError`), `timeout_uncertain` without retries, owned `httpx.AsyncClient` cleanup (`aclose()`) without closing injected clients, and a single monotonic deadline in `verify_fan_mode_state()`.

## 4. Explicit Exclusions

- Preset activation (`climate.set_preset_mode`), HVAC mode switching, temperature setpoint changes, swing/horizontal swing, humidity control, and generic `call_service` calls are excluded from this slice.
- No live Home Assistant instance or physical HVAC hardware was actuated.

## 5. Verification Evidence (Remediation on `feat/p7-4-2-6-climate-fan-mode-actuation`)

*(Windows host, Python 3.14, isolated migrated temporary SQLite DB via `apply_pending_migrations()` and `NullPool` file-backed SQLite for threaded/cross-process concurrency tests)*

- **Dedicated fan-mode & migration startup suites** (`python -m pytest tests/test_homeassistant_climate_fan_mode_actuation.py tests/test_database_migrations_startup.py -q`): **`133 passed, 2 warnings in 58.55s`** (exit `0`, including `110` fan-mode tests and `23` migration startup tests verifying upgrade from `c3d4e5f6a7b8` to `d4e5f6a7b8c9`), plus 3x concurrency-subset repeats (`3 passed, 107 deselected` in `7.91s`, `7.06s`, `6.46s`).
- **Climate-focused eight-suite regression** (`python -m pytest tests/test_homeassistant_climate_fan_mode_actuation.py tests/test_homeassistant_climate_mode_actuation.py tests/test_homeassistant_climate_actuation.py tests/test_homeassistant_climate_awareness.py tests/test_homeassistant_api.py tests/test_tool_execution_engine.py tests/test_p10_3_2_operator_execution_lifecycle.py tests/test_workflow_synthesis.py -q`): **`462 passed, 21 warnings in 74.71s (0:01:14)`** (exit `0`).
- **Workflow/execution eight-suite regression** (`python -m pytest tests/test_homeassistant_climate_fan_mode_actuation.py tests/test_homeassistant_climate_mode_actuation.py tests/test_homeassistant_climate_actuation.py tests/test_homeassistant_api.py tests/test_tool_execution_engine.py tests/test_p10_3_2_operator_execution_lifecycle.py tests/test_workflow_coordination.py tests/test_workflow_synthesis.py -q`): **`376 passed, 21 warnings in 94.94s (0:01:34)`** (exit `0`).
- **Full backend suite** (`python -m pytest -q`): **`1526 passed, 5 skipped, 31 warnings in 397.73s (0:06:37)`** (exit `0`).
- **Static checks**: `python -m compileall -q pico tests` (exit `0`); `git diff --check` (exit `0`); Ruff baseline comparison vs `origin/main` (`22e59713f32f84052080402dfaf838ffeb1f912b`) shows `0` newly introduced lint errors across all changed and new Python files (with `pico/services/execution_engine.py` reduced from `25` to `23` and all 4 new Python files at `0`), and `ruff format --check` passed on the new Python files.
