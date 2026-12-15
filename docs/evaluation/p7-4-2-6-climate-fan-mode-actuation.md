# P7.4.2.6 — Allowlisted Home Assistant Climate Fan-Mode Actuation

## 1. Milestone & Scope

Milestone **P7.4.2.6** adds explicitly allowlisted, approval-gated Home Assistant climate fan-mode switching (`climate.set_fan_mode`) on top of the Stage D climate awareness and actuation architecture established through P7.4.2.5 (`PR #143`, `22e5971`).

- **Read-only planning**: `HomeAssistantClimateService.assess_fan_mode_feasibility` (`pico/homeassistant/climate.py`) inspects server allowlists and performs a single read-only `GET /api/states/{entity_id}` check via `HomeAssistantClient`, returning a typed `ClimateFanModePlan` (`is_mutation_performed=False`, `physical_device_connectivity_claimed=False`).
- **Precondition, dispatch & verification boundary**: `validate_climate_fan_mode_actuation_preconditions` and `HomeAssistantClimateActuationService.{create_fan_mode_plan, dispatch_fan_mode_actuation, verify_fan_mode_state}` (`pico/homeassistant/actuation.py`) enforce all independent safety gates, `ClimateEntityFeature.FAN_MODE = 8`, fresh pre-dispatch verification, single-shot REST dispatch (`POST /api/services/climate/set_fan_mode`), and independent read-after-write verification.
- **Capability & Approval Engine integration**: `HomeAssistantClimateFanModeActuationCapability` (`homeassistant.allowlisted_climate_fan_mode_actuate`, `pico/capabilities/homeassistant/ha_actuation.py`) runs exclusively through `ToolExecutionEngine` (`pico/services/execution_engine.py`), enforcing `RiskTier.HIGH`, `consequential=True`, `idempotent=False`, `max_retries=0`, and `homeassistant:actuate` permission.
- **REST API**: `pico/api/homeassistant.py` exposes:
  - `POST /api/homeassistant/climate/fan-mode/plan`
  - `POST /api/homeassistant/climate/fan-mode/propose`
  - `GET /api/homeassistant/climate/fan-mode/execution/{execution_id}`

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
- Dispatch enforces `follow_redirects=False`, strict `2xx` acceptance (`401`/`403` `AuthorizationError`), `timeout_uncertain` without retries, owned `httpx.AsyncClient` cleanup (`aclose()`) without closing injected clients, and a single monotonic deadline in `verify_fan_mode_state()`.

## 4. Explicit Exclusions

- Preset activation (`climate.set_preset_mode`), HVAC mode switching, temperature setpoint changes, swing/horizontal swing, humidity control, and generic `call_service` calls are excluded from this slice.
- No live Home Assistant instance or physical HVAC hardware was actuated.

## 5. Verification Evidence (Commit `108fa749c6e09537f2f617cd327df01af3fb5f44`)

*(Windows host, Python 3.14.7, isolated migrated temporary SQLite DB via `apply_pending_migrations()`)*

- **Dedicated fan-mode suite** (`python -m pytest tests/test_homeassistant_climate_fan_mode_actuation.py -q`): **`74 passed, 1 warning in 7.07s`** (exit `0`).
- **Climate-focused eight-suite regression** (`python -m pytest tests/test_homeassistant_climate_fan_mode_actuation.py tests/test_homeassistant_climate_mode_actuation.py tests/test_homeassistant_climate_actuation.py tests/test_homeassistant_climate_awareness.py tests/test_homeassistant_api.py tests/test_tool_execution_engine.py tests/test_p10_3_2_operator_execution_lifecycle.py tests/test_workflow_synthesis.py -q`): **`433 passed, 21 warnings in 65.23s (0:01:05)`** (exit `0`).
- **Workflow/execution eight-suite regression** (`python -m pytest tests/test_homeassistant_climate_fan_mode_actuation.py tests/test_homeassistant_climate_mode_actuation.py tests/test_homeassistant_climate_actuation.py tests/test_homeassistant_api.py tests/test_tool_execution_engine.py tests/test_p10_3_2_operator_execution_lifecycle.py tests/test_workflow_coordination.py tests/test_workflow_synthesis.py -q`): **`347 passed, 21 warnings in 97.77s (0:01:37)`** (exit `0`).
- **Full backend suite** (`python -m pytest -q`): **`1489 passed, 5 skipped, 30 warnings in 385.63s (0:06:25)`** (exit `0`).
- **Static checks**: `python -m compileall -q pico tests tools` (exit `0`); `git diff --check` (exit `0`); `ruff check` & `ruff format --check` clean on `tests/test_homeassistant_climate_fan_mode_actuation.py`, `pico/capabilities/homeassistant/__init__.py`, and `pico/homeassistant/sanitizer.py` (pre-existing lint/format findings remain on the 9 modified legacy Python files).
