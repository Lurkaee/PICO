# OJ-PICO-03: Governed Trace-Driven Routing-Policy Learning

## 1. Baseline & Upstream Reference

- **PICO Canonical Baseline (`origin/main`)**: `ec22ac04b1530a6539815a628d24df13c74d3ebe` (includes OJ-PICO-02 merge)
- **Feature Branch**: `feat/openjarvis-pico-03-trace-learning`
- **Upstream OpenJarvis Repository**: `https://github.com/open-jarvis/OpenJarvis`
- **Upstream Pinned Commit**: `89d48f9fbe39d9913c69185a861d2e2207395f95` (Apache-2.0)

> **Governance Guarantee:** OJ-PICO-03 provides **governed, recommendation-only** routing-policy adaptation. It does **not** perform autonomous online learning or automatic policy mutation.

## 2. Upstream OpenJarvis Inspection

### Mechanisms Adapted vs. Rejected

| Upstream Mechanism | Disposition | Rationale |
|---|---|---|
| Read-only per-route aggregation (`RouteStats`) | **Adapted (hardened)** | Adapted into `RouteCohortStats` with strict 7-dimension compatibility cohorts, request-level independence clustering, Wilson 95% confidence intervals, and explicit truncation reporting. |
| Minimum sample threshold (`min_samples`) | **Adapted (tightened)** | Raised default from `5` to `10` independent `(conversation_id, message_id)` observations per route, paired with Wilson CI separation and temporal drift checks. |
| Direct `_policy_map` mutation (`observe()`, `update_from_traces()`) | **Rejected** | Violates PICO's human-approval governance requirement; replaced with non-activating `RoutingPolicyRecommendation` and immutable `GovernanceHandoffArtifact`. |
| Raw `trace.query` inspection & `feedback` scoring | **Rejected** | Violates PICO privacy gates; PICO never inspects raw prompts or manufactures user satisfaction scores. |
| Reading from `TraceStore` (`traces.db`) | **Rejected** | PICO's authoritative durable history is `RoutingDecision` (and `EventLedgerRepository` / `ToolExecution` for execution auditing). OJ-PICO-02 `TraceCollector` is ephemeral and non-authoritative. |

## 3. PICO Architecture & Hardened Metadata

- **`RoutingService` (`pico/services/routing_service.py`)**: Stateless deterministic policy engine defining explicit source-controlled `ROUTING_POLICY_VERSION = "routing-policy/1.0.0"`:
  - **MAJOR** bump: changes to classification/privacy invariants, rule precedence, or cloud-eligibility boundaries.
  - **MINOR** bump: additions/modifications to routing rules, task-category mappings, or fallback logic that can alter route selection for identical inputs.
  - **PATCH** bump: non-behavioral metadata schema changes or documentation updates.
- **`build_routing_metadata()`**: Persists only allowlisted structural routing fields (`policy_version`, `requested_profile`, `fallback_profiles`, and optional `reason`) in `RoutingDecision.metadata_json` without any database migration. Raw prompts, user content, credentials, and private context are never persisted.
- **Writers updated**: `pico/api/chat.py` and `pico/workflow/synthesis_service.py` persist `build_routing_metadata(decision)` when creating `RoutingDecision` rows.
- **Legacy records**: Historical records without `policy_version` remain `policy_version=None` and fail closed as `INELIGIBLE_MISSING_POLICY_VERSION`. A default like `"v1"` is never fabricated.

## 4. Evidence Collection, Eligibility & Cohort Compatibility

1. **Bounded Recency Collection (`pico/learning/evidence.py`)**:
   - `collect_from_routing_decisions_window()` orders by `(created_at DESC, id DESC)` to retrieve the **most recent** eligible window, enforces explicit bounds (`1 <= limit <= MAX_COLLECTION_LIMIT = 10_000`), and returns `EvidenceCollectionResult` with exact `inspected_count`, `total_matching_count`, `truncated`, and `omitted_count`.
   - `collect_from_tool_executions_window()` never fabricates pseudo-route fields (`selected_profile`, `provider`, `model_name`, `task_category`, or `policy_version`). Standalone `ToolExecution` records represent capability executions, not model-routing decisions, and are excluded from routing-policy comparisons as `INELIGIBLE_UNCORRELATED_CAPABILITY`.
2. **Strict Eligibility Validation (`EvidenceValidator`)**:
   - **Privacy Gate**: Fail-closed on missing/unknown classifications; excludes `SENSITIVE` and `SECRET` by default (only `PUBLIC` and `INTERNAL` permitted).
   - **Authoritative Gate**: Rejects `EPHEMERAL_TRACE` / `authoritative=False` records.
   - **Policy Version Gate**: Rejects missing/invalid versions (`INELIGIBLE_MISSING_POLICY_VERSION`) and out-of-policy versions (`INELIGIBLE_STALE_POLICY`).
   - **Cohort Metadata Gate**: Requires valid `task_category`, route identity (`selected_profile`, `provider`, `model_name`), `decision_rule`, boolean `cloud_approved`, and boolean `fallback_occurred`.
   - **Independence Provenance Gate**: Requires `conversation_id` and `message_id` to establish an independent observation unit (`require_independence_provenance=True` by default).
   - **Deduplication & Synthetic Exclusion**: Detects duplicates/replays, contradictory `correlation_id` values, and synthetic/mock runs.
3. **Cohort Compatibility Model (`CohortKey`)**:
   - Cohorts isolate `(task_category, data_classification, policy_version, decision_rule, cloud_approved, fallback_occurred, requested_profile)`.
   - Different decision rules, cloud-approval states, fallback states, policy versions, or requested profiles are never mixed as interchangeable alternatives.

## 5. Statistical Independence, Baseline Selection & Provenance

- **Independent Observation Unit**: Within each `(cohort, route)` bucket, multiple `RoutingDecision` rows sharing `(conversation_id, message_id)` are conservatively collapsed into **one** independent observation. Conflicting step outcomes resolve deterministically (`failure` > `timeout` > `success`). `sample_count` counts independent clusters; `raw_record_count` counts underlying rows.
- **Wilson Score Confidence Intervals**: Computed over `sample_count` independent observations. Note: this remains observational inference and assumes requests across distinct messages are independent.
- **Explicit Baseline Selection**: `RoutingPolicyAdvisor._select_baseline()` never substitutes the highest-volume route as the active policy baseline. Callers must provide an explicit, validated `baseline_overrides[cohort]` route label; missing or invalid overrides withhold recommendations with an explicit reason.
- **Complete Provenance & Truncation Safety**:
  - Provenance SHA-256 digests (full 64 hex chars) cover all 7 cohort fields, window bounds, route labels, counts, and full sorted `evidence_ids` for baseline and candidate separately.
  - If `evidence_ids` are capped (`max_evidence_ids_per_route`), `compare_routes()` returns `INCOMPLETE_PROVENANCE` rather than `RECOMMENDED`.
  - If collection or validation is truncated, recommendations are withheld (`TRUNCATED_EVALUATION`) and all counts/limits are exposed explicitly on `GovernanceHandoffArtifact`.
  - `GovernanceHandoffArtifact.ineligible_counts` is wrapped in `MappingProxyType` so callers cannot mutate frozen artifacts.
  - `_seen_digests` provides **in-process** deduplication only; it is not durable across process restarts.

## 6. Consequence of Static Deterministic Routing & Deferred Work

- **Static `RoutingService`**: Because PICO's current `RoutingService` deterministically selects a single rule and route per input condition, historical observational logs rarely (or never) contain apples-to-apples alternative routes inside the same strict `CohortKey`. **Returning zero recommendations / an inconclusive result is the honest, expected output** when observational data lacks comparable alternatives.
- **No counterfactual replay**: Live capability/model execution is never triggered during evaluation.
- **Missing durable dimensions**: Hardware/runtime context and human quality ratings are not persisted and are never fabricated.
- **Deferred**: **OJ-PICO-04** (Skills Manager & Procedural Memory Lifecycle) remains explicitly deferred.

## 7. Local Verification

- `python -m pytest tests/test_routing_learning.py -v`
- `python -m pytest tests/test_routing_learning.py tests/test_routing_service.py tests/test_eventbus_tracecollector.py tests/test_openjarvis_adapter.py tests/test_event_ledger.py tests/test_tool_execution_engine.py -q`
- `python -m compileall -q pico tests tools`
- `python -m ruff check pico/learning pico/services/routing_service.py pico/api/chat.py pico/workflow/synthesis_service.py tests/test_routing_learning.py`
- `git diff --check`
