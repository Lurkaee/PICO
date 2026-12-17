# OJ-PICO-03: Governed Trace-Driven Routing-Policy Learning

## 1. Baseline & Upstream Reference

- **PICO Canonical Baseline (`origin/main`)**: `ec22ac04b1530a6539815a628d24df13c74d3ebe` (includes OJ-PICO-02 merge)
- **Feature Branch**: `feat/openjarvis-pico-03-trace-learning`
- **Upstream OpenJarvis Repository**: `https://github.com/open-jarvis/OpenJarvis`
- **Upstream Pinned Commit**: `89d48f9fbe39d9913c69185a861d2e2207395f95` (Apache-2.0)

> **Governance Guarantee:** OJ-PICO-03 provides **governed, recommendation-only** routing-policy adaptation. It does **not** perform autonomous online learning or automatic policy mutation.

## 2. Upstream OpenJarvis Inspection

### Inspected Modules
- `src/openjarvis/traces/analyzer.py`: `TraceAnalyzer`, `RouteStats`, `ToolStats`, `StepTypeStats`, `TraceSummary` — read-only aggregation over `TraceStore` (`traces.db`).
- `src/openjarvis/learning/routing/learned_router.py`: `LearnedRouterPolicy` — groups traces via `classify_query(trace.query)`, computes composite scores (`0.6 * success_rate + 0.4 * feedback`), requires `min_samples=5`, and mutates `_policy_map` directly via `update_from_traces()`, `observe()`, and `update()`.
- `src/openjarvis/learning/routing/heuristic_reward.py`: `HeuristicRewardFunction` — normalized weighted sum of latency, cost, and token efficiency.
- `src/openjarvis/learning/routing/router.py`: `HeuristicRouter` — rule-based routing over `ModelRegistry`.

### Mechanisms Adapted vs. Rejected

| Upstream Mechanism | Disposition | Rationale |
|---|---|---|
| Read-only per-route aggregation (`RouteStats`) | **Adapted (hardened)** | Clean concept, adapted into `RouteCohortStats` grouped by `(task_category, data_classification, policy_version)` with Wilson 95% confidence intervals and bounded windows. |
| Minimum sample threshold (`min_samples`) | **Adapted (tightened)** | Raised default from `5` to `10` per route and paired with Wilson CI separation and temporal drift checks. |
| Direct `_policy_map` mutation (`observe()`, `update_from_traces()`) | **Rejected** | Violates PICO's human-approval governance requirement; replaced with non-activating `RoutingPolicyRecommendation` and `GovernanceHandoffArtifact`. |
| Raw `trace.query` inspection & `feedback` scoring | **Rejected** | Violates PICO privacy gates; PICO does not inspect raw prompts or manufacture user satisfaction scores. |
| Reading from `TraceStore` (`traces.db`) | **Rejected** | PICO's authoritative durable history is `RoutingDecision`, `ToolExecution`, and `EventLedgerRepository`; OJ-PICO-02 `TraceCollector` is ephemeral and non-authoritative. |

## 3. PICO Architecture Audit

- **`RoutingService` (`pico/services/routing_service.py`)**: Stateless deterministic policy engine (`RULE_SECRET_LOCAL_PIN`, `RULE_PRIVATE_LOCAL_PIN`, `RULE_CLOUD_ELIGIBLE_APPROVED`, `RULE_LOCAL_DEFAULT_FALLBACK`).
- **`RoutingDecision` (`pico/models/routing_decision.py`, `pico/repositories/routing_decision_repo.py`)**: Durable SQLAlchemy table `routing_decisions` storing `task_category`, `data_classification`, `selected_profile`, `provider`, `model_name`, `decision_rule`, `cloud_approved`, `fallback_occurred`, `outcome`, `prompt_tokens`, `completion_tokens`, `latency_ms`, `estimated_cost_cents`, `created_at`, `metadata_json`.
- **`ToolExecution` & `EventLedgerRepository`**: Authoritative execution lifecycle and verification status (`verification_status="passed"`).
- **`EventBus` & `TraceCollector` (`pico/observability/`)**: Bounded, in-memory, ephemeral observational components. They are **not** used as durable training evidence.
- **Schema / Dependency Constraint**: Zero new external dependencies and zero database schema migrations are introduced.

## 4. PICO-Native Learning Architecture (`pico/learning/`)

1. **Evidence Collection (`pico/learning/evidence.py`)**:
   - `collect_from_routing_decisions()` and `collect_from_tool_executions()` read bounded windows from PICO's durable tables.
   - `RoutingPolicyAdvisor.summarize_ephemeral_observations(collector)` provides a strictly non-authoritative (`authoritative=False`) diagnostic summary of `TraceCollector` that never feeds into recommendations.
2. **Evidence Validation (`EvidenceValidator`)**:
   - **Privacy Gate**: Fail-closed on missing/unknown classifications; excludes `SENSITIVE` and `SECRET` by default (only `PUBLIC` and `INTERNAL` permitted).
   - **Authoritative Gate**: Rejects `EPHEMERAL_TRACE` / `authoritative=False` records.
   - **Provenance & Deduplication**: Requires stable `decision_id` or `execution_id`, detects contradictory `correlation_id` values, and deduplicates replayed records.
   - **Outcome & Verification Gating**: Excludes `cancelled`, `awaiting_approval`, `approval_denied`, `rejected`, `pending`, `running`, `synthetic` (`provider == "mock"` or `synthetic=True`), and `verification_failed` / unverified `ToolExecution` records from positive recommendations. Trustworthy `failed` and `timed_out` records are retained for negative evaluation only.
   - **Policy Version Gate**: Optional `allowed_policy_versions` rejects stale/incompatible versions.
3. **Conservative Evaluation (`pico/learning/evaluator.py`)**:
   - Computes exact **95% Wilson score confidence intervals** (`wilson_score_interval`) per `(task_category, data_classification, policy_version)` cohort.
   - Never compares across incompatible cohorts (`INCOMPATIBLE_COHORT`).
   - Requires `min_samples_per_route >= 10`, `min_success_rate_delta >= 0.05`, non-overlapping Wilson CIs (`candidate.wilson_ci_low > baseline.wilson_ci_high`), and no temporal drift (`drift_threshold = 0.20`).
4. **Recommendation & Governance Handoff (`pico/learning/recommender.py`)**:
   - Produces immutable `RoutingPolicyRecommendation` items (`status = ProposalStatus.PROPOSED_PENDING_REVIEW`, `auto_apply_permitted = False`) inside a `GovernanceHandoffArtifact` (`requires_human_approval = True`, `target_policy_authority = "pico.services.routing_service.RoutingService"`).
   - Deduplicates identical evidence/cohort proposals via SHA-256 `provenance_digest`.

## 5. Known Limitations & Deferred Work

- **No counterfactual replay**: Observational logs cannot simulate how an unselected model would have performed on the exact same historical prompt; live capability execution is never triggered during evaluation.
- **Missing durable dimensions**: `RoutingDecision` does not persist hardware/runtime context or human quality ratings; OJ-PICO-03 does not fabricate these metrics.
- **Static `RoutingService`**: `RoutingService` does not yet have a dynamic policy-registry table; recommendations are delivered as reviewable `GovernanceHandoffArtifact` proposals for human-approved policy updates.
- **Deferred**: **OJ-PICO-04** (Skills Manager & Procedural Memory Lifecycle) remains explicitly deferred.

## 6. Local Verification

- `python -m pytest tests/test_routing_learning.py -v`
- `python -m pytest tests/test_routing_learning.py tests/test_routing_service.py tests/test_eventbus_tracecollector.py tests/test_openjarvis_adapter.py tests/test_event_ledger.py tests/test_tool_execution_engine.py -q`
- `python -m compileall -q pico tests tools`
- `python -m ruff check pico/learning tests/test_routing_learning.py`
- `git diff --check`
