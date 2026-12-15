# P7.4.2.5 — Allowlisted Home Assistant HVAC Mode Actuation

## 1. Scope & Architecture

Milestone **P7.4.2.5** adds explicitly allowlisted, approval-gated Home Assistant HVAC operating-mode switching (`climate.set_hvac_mode`) on top of the existing Stage D climate awareness and actuation architecture:

- **Read-only planning**: `HomeAssistantClimateService.assess_mode_feasibility` (`pico/homeassistant/climate.py`) inspects server allowlists and performs a single read-only `GET /api/states/{entity_id}` check via `HomeAssistantClient`, returning a typed `ClimateModePlan` (`is_mutation_performed=False`, `physical_device_connectivity_claimed=False`).
- **Precondition & dispatch boundary**: `validate_climate_mode_actuation_preconditions` and `HomeAssistantClimateActuationService.{create_mode_plan, dispatch_mode_actuation, verify_mode_state}` (`pico/homeassistant/actuation.py`) enforce all independent safety gates, fresh pre-dispatch verification, single-shot REST dispatch (`POST /api/services/climate/set_hvac_mode`), and independent read-after-write verification.
- **Capability & Approval Engine integration**: `HomeAssistantClimateModeActuationCapability` (`homeassistant.allowlisted_climate_mode_actuate`, `pico/capabilities/homeassistant/ha_actuation.py`) runs exclusively through `ToolExecutionEngine` (`pico/services/execution_engine.py`), enforcing `RiskTier.HIGH`, `consequential=True`, `idempotent=False`, `max_retries=0`, and `homeassistant:actuate` permission.
- **REST API**: `pico/api/homeassistant.py` exposes:
  - `POST /api/homeassistant/climate/mode/plan`
  - `POST /api/homeassistant/climate/mode/propose`
  - `GET /api/homeassistant/climate/mode/execution/{execution_id}`

## 2. Server Configuration Contract

| Setting | Default | Description |
| --- | --- | --- |
| `HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED` | `False` | Dedicated feature gate for HVAC operating-mode actuation. |
| `HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST` | `"{}"` | Strict JSON object mapping exact `climate.*` entity IDs to non-empty lists of permitted HVAC mode strings (e.g., `{"climate.example_unit":["heat","cool","off"]}`). |

Validation invariants (`validate_climate_mode_allowlist`):
- Empty (`"{}"`, `""`) or malformed JSON fails closed (`ValidationError`).
- Duplicate entity keys or duplicate mode entries fail closed.
- Entity IDs must be exact `climate.<name>` strings with no wildcards (`*`, `?`), slashes, or leading/trailing whitespace, and must also be present in `HOME_ASSISTANT_CLIMATE_ALLOWLIST`.
- Mode lists must be non-empty lists of exact, non-empty strings without whitespace or wildcards.
- Callers and models cannot supply or override `HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST` or `hvac_modes`.

## 3. Authorization & Safety Gates

All of the following must hold before any HVAC mode actuation is proposed or dispatched:
1. `HOME_ASSISTANT_ENABLED=true` and `HOME_ASSISTANT_ACCESS_TOKEN` configured.
2. `HOME_ASSISTANT_ACTUATION_ENABLED=true`
3. `HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED=true`
4. `HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED=true`
5. `HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED=true`
6. `APPROVAL_SECRET_TOKEN` configured server-side.
7. Exact target entity membership in both `HOME_ASSISTANT_CLIMATE_ALLOWLIST` and `HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST`, and target mode membership in the entity's server-side mode list.
8. Caller holds `homeassistant:actuate` permission and valid paired local operator / approval token authorization (Policy A; no loopback bypass).
9. Explicit human operator approval ticket bound to the canonical SHA-256 `input_digest`.

## 4. Mode Feasibility Semantics (`ClimateModePlan`)

Read-only planning (`POST /api/homeassistant/climate/mode/plan`) never issues mutations (`is_mutation_performed=False`) and distinguishes:
- `ready`: Entity and mode are allowlisted, live state is reachable and consistent, target mode is advertised in `hvac_modes`, and current mode differs from target.
- `already_satisfied`: Entity is already in `requested_hvac_mode` (`is_mutation_needed=False`).
- `disabled`: One or more required integration/awareness/mode-actuation gates are disabled.
- `not_allowlisted`: Entity ID is invalid, missing from `HOME_ASSISTANT_CLIMATE_ALLOWLIST`, or missing from `HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST`.
- `mode_not_permitted`: Requested mode is not in the server-side `HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST` for that entity.
- `mode_unsupported`: Requested mode is permitted by server config but not advertised in the entity's live `hvac_modes`.
- `state_unavailable`: Entity not found, unreachable, or reporting `unavailable`/`unreachable`.
- `state_unknown`: Entity state is `unknown`, missing, or entity ID mismatched.
- `metadata_invalid`: Missing, non-list, empty, malformed, or duplicate `hvac_modes`, or reported current mode not in `hvac_modes`.

## 5. Trusted Observation Snapshot, Approval & Digest Binding

- `HomeAssistantClimateModeActuationInput` uses `ConfigDict(extra="forbid")` and explicitly rejects untrusted fields (`allowlist`, `mode_allowlist`, `permitted_modes`, `hvac_modes`, `available_modes`, `current_hvac_mode`, `service`, `service_name`, `payload`, `permission`, `permissions`, `approver`, `input_digest`, `digest`, `trusted`, `_trusted`, `provenance`).
- **Required Server-Trusted Snapshot**: `expected_current_hvac_mode`, `expected_hvac_modes`, `expected_mode_allowlist_digest`, `bound_capability_id`, and `bound_capability_version` are all **required** on `HomeAssistantClimateModeActuationInput`, and the model validator verifies that `expected_current_hvac_mode` is non-empty and not `unavailable`/`unreachable`/`unknown`, and that both `expected_current_hvac_mode` and `target_hvac_mode` belong to `expected_hvac_modes`.
- **Protected Submission Boundary**:
  - `HomeAssistantClimateModeActuationCapability.prepare_input()` rejects any caller-supplied `expected_current_hvac_mode`, `expected_hvac_modes`, `expected_mode_allowlist_digest`, `bound_capability_id`, or `bound_capability_version` in `input_data` (regardless of value, including `None`).
  - `prepare_input()` requires an active `TrustedClimateModeSnapshot` bound via the server-only `ContextVar` (`trusted_climate_mode_snapshot(...)` in `pico/homeassistant/climate.py`), which is set exclusively inside `POST /api/homeassistant/climate/mode/propose` after `assess_mode_feasibility()` returns `ready` or `already_satisfied` with a valid, non-empty observation.
  - Generic `POST /api/tools/executions`, direct `ToolExecutionEngine.submit()` calls without the server binding, and workflow/delegation paths all fail closed (`ValidationError`) and cannot manufacture, substitute, omit, or null out the observation snapshot.
- **Digest & Execution-Time Invalidation**:
  - `POST /api/homeassistant/climate/mode/propose` binds the server-observed `expected_current_hvac_mode` and `expected_hvac_modes` into `execution.input_json` and `execution.input_digest` in `awaiting_approval` status. Untrustworthy observations (`state_unavailable`, `state_unknown`, `metadata_invalid`, `mode_unsupported`) fail closed on proposal without creating an execution.
  - `ToolExecutionEngine.execute()` re-validates `execution.input_json` against `HomeAssistantClimateModeActuationInput`, re-verifies triple-digest agreement, and re-validates `HOME_ASSISTANT_CLIMATE_ALLOWLIST`, `HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST`, and `expected_mode_allowlist_digest`; any post-approval change fails closed with `AuthorizationError` and records `authorization_denied` in the Event Ledger.
  - `GET /api/homeassistant/climate/mode/execution/{execution_id}` enforces `capability_id == "homeassistant.allowlisted_climate_mode_actuate"` isolation.

## 6. Dispatch & Independent Verification Boundaries

- Immediately prior to dispatch, `dispatch_mode_actuation` performs a fresh read-only `assess_mode_feasibility` check, verifies `expected_current_hvac_mode` and `expected_hvac_modes` against the live Home Assistant observation (blocking stale-state or changed `hvac_modes` with zero mutations), skips mutation with `already_satisfied` if already in target mode, and blocks replay via `execution_id` tracking.
- At most one `POST /api/services/climate/set_hvac_mode` call is issued with exact JSON payload `{"entity_id": <entity_id>, "hvac_mode": <hvac_mode>}`.
- Retries are prohibited (`max_retries=0`); timeouts return `dispatch_status="timeout_uncertain"` without retrying.
- `verify_mode_state` independently polls `GET /api/states/{entity_id}` and confirms the reported state matches `target_hvac_mode` and is present in valid `hvac_modes`. `physical_device_connectivity_claimed` is always `False`.

## 7. Explicit Unsupported Features & Limitations

- Fan mode control (`climate.set_fan_mode`) and preset activation (`climate.set_preset_mode`) are **not** supported in this slice.
- Combined temperature + HVAC mode changes in a single operation are not supported.
- Automatic intermediate mode transitions and generic `call_service` calls are prohibited.
- No live Home Assistant instance or physical HVAC equipment was actuated during verification; all tests use mocked HTTP transports and synthetic fixtures.

## 8. Test Evidence & Validation Results

- **Dedicated HVAC mode actuation suite** (`tests/test_homeassistant_climate_mode_actuation.py`, Windows host, Python 3.14.7, migrated temporary SQLite DB): **90 passed, 0 failed, 0 skipped** (`12 warnings in 22.63s`; covers all 5 planner/actuation gates, allowlist validation, read-only planning, generic `/api/tools/executions` & direct `ToolExecutionEngine.submit()` & workflow-style metadata rejection, dedicated proposal snapshot/digest binding, stale `current_hvac_mode` & `hvac_modes` blocking, corrupted/null snapshot rejection, post-approval config invalidation, single-transaction conditional approval invalidation, transaction rollback on ledger failure, concurrent `claim_for_execution` vs `invalidate_queued_approval_atomically` race across separate SQLite sessions, central pre-claim `APPROVAL_SECRET_TOKEN` gate regression, concurrent `claim_barrier` atomic DB claim across separate SQLite sessions, advertised `hvac_modes` drift, single-shot dispatch, timeout uncertainty, verification failure modes, replay prevention, redacted ledger audit, and REST API isolation).
- **Targeted seven-suite regression run** (`tests/test_homeassistant_climate_mode_actuation.py`, `tests/test_homeassistant_climate_actuation.py`, `tests/test_homeassistant_api.py`, `tests/test_tool_execution_engine.py`, `tests/test_p10_3_2_operator_execution_lifecycle.py`, `tests/test_workflow_coordination.py`, `tests/test_workflow_synthesis.py`): **271 passed, 20 warnings in 70.42s (0:01:10)** (exit code `0`).
- **Prior targeted six-suite regression run** (`tests/test_homeassistant_climate_mode_actuation.py`, `tests/test_homeassistant_climate_actuation.py`, `tests/test_homeassistant_api.py`, `tests/test_tool_execution_engine.py`, `tests/test_p10_3_2_operator_execution_lifecycle.py`, `tests/test_workflow_synthesis.py`, prior head `158815f`): **255 passed, 21 warnings in 57.26s** (latest CAS hardening).
- **Separate 8-suite Home Assistant regression run** (`test_homeassistant_climate_mode_actuation.py`, `test_homeassistant_climate_awareness.py`, `test_homeassistant_climate_actuation.py`, `test_homeassistant_api.py`, `test_homeassistant_capabilities.py`, `test_homeassistant_hardening.py`, `test_homeassistant_readiness.py`, `test_homeassistant_config.py`, recorded on prior head `96a88d7` before the hardening tests in `563a389`/`158815f`): **312 passed, 0 failed, 0 skipped** in 30.31s.
- **Full backend test suite** (`python -m pytest -q`, Windows host, Python 3.14.7, migrated temporary SQLite DB): **1415 passed, 5 skipped, 30 warnings in 382.82s (0:06:22)** (exit code `0`).
- **Compile & diff checks**: `python -m compileall -q pico tests tools` (exit code `0`), `git diff --check` (exit code `0`).
- **Ruff checks**:
  - `tests/test_homeassistant_climate_mode_actuation.py`: `ruff check` passed (0 errors), `ruff format --check` passed.
  - Modified legacy files vs base `34b4567313f25ed33c083d6083dcfd51cbff5288`: Base had 166 findings (`147 E501`, `10 F401`, `8 I001`, `1 F841`); HEAD has 159 findings (`140 E501`, `10 F401`, `8 I001`, `1 F841`) — 0 newly introduced findings.
