"""Tests for OJ-PICO-03: governed, trace-driven routing-policy learning."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from pico.db.base import Base
from pico.learning import (
    MAX_COLLECTION_LIMIT,
    CohortKey,
    ComparisonOutcome,
    EligibilityStatus,
    EvidenceSourceType,
    EvidenceValidator,
    ExecutionEvidence,
    ProposalStatus,
    RouteEvaluator,
    RoutingPolicyAdvisor,
    collect_from_routing_decisions_window,
    collect_from_tool_executions_window,
    wilson_score_interval,
)
from pico.models.routing_decision import RoutingDecision
from pico.models.tool_execution import ToolExecution
from pico.observability import EventBus, PicoEventType, TraceCollector
from pico.services.routing_service import (
    ROUTING_POLICY_VERSION,
    RoutingService,
    build_routing_metadata,
)


def _make_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _ev(
    idx: int,
    *,
    source_type: EvidenceSourceType = EvidenceSourceType.ROUTING_DECISION,
    authoritative: bool = True,
    task_category: str | None = "planning",
    data_classification: str = "PUBLIC",
    selected_profile: str | None = "local-small",
    provider: str | None = "ollama",
    model_name: str | None = "qwen2.5:7b",
    outcome: str = "success",
    policy_version: str | None = ROUTING_POLICY_VERSION,
    decision_rule: str | None = "RULE_CLOUD_ELIGIBLE_APPROVED",
    cloud_approved: bool | None = True,
    fallback_occurred: bool | None = False,
    requested_profile: str | None = None,
    requested_profile_known: bool = True,
    verification_status: str | None = None,
    latency_ms: float | None = 120.0,
    synthetic: bool = False,
    decision_id: str | None = None,
    execution_id: str | None = None,
    correlation_id: str | None = None,
    conversation_id: str | None = None,
    message_id: str | None = None,
    step_index: int | None = 0,
    occurred_at: datetime | None = None,
) -> ExecutionEvidence:
    return ExecutionEvidence(
        evidence_id=f"ev-{idx}",
        source_type=source_type,
        authoritative=authoritative,
        task_category=task_category,
        data_classification=data_classification,
        selected_profile=selected_profile,
        provider=provider,
        model_name=model_name,
        outcome=outcome,
        policy_version=policy_version,
        decision_rule=decision_rule,
        cloud_approved=cloud_approved,
        fallback_occurred=fallback_occurred,
        requested_profile=requested_profile,
        requested_profile_known=requested_profile_known,
        verification_status=verification_status,
        latency_ms=latency_ms,
        synthetic=synthetic,
        decision_id=decision_id if decision_id is not None else f"dec-{idx}",
        execution_id=execution_id,
        correlation_id=correlation_id,
        conversation_id=conversation_id if conversation_id is not None else f"conv-{idx:03d}",
        message_id=message_id if message_id is not None else f"msg-{idx:03d}",
        step_index=step_index,
        occurred_at=occurred_at,
    )


def _cohort(
    *,
    task_category: str = "planning",
    data_classification: str = "PUBLIC",
    policy_version: str = ROUTING_POLICY_VERSION,
    decision_rule: str = "RULE_CLOUD_ELIGIBLE_APPROVED",
    cloud_approved: bool = True,
    fallback_occurred: bool = False,
    requested_profile: str | None = None,
) -> CohortKey:
    return CohortKey(
        task_category=task_category,
        data_classification=data_classification,
        policy_version=policy_version,
        decision_rule=decision_rule,
        cloud_approved=cloud_approved,
        fallback_occurred=fallback_occurred,
        requested_profile=requested_profile,
    )


# ---------------------------------------------------------------------------
# 1. Recency & bounded collection
# ---------------------------------------------------------------------------


def test_collect_routing_decisions_selects_most_recent_window_with_tie_breaker() -> None:
    SessionLocal = _make_session_factory()
    base = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    with SessionLocal() as db:
        for i in range(6):
            # Tie timestamp on i=4 and i=5 to verify deterministic id tie-break
            ts = base + timedelta(minutes=4 if i in (4, 5) else i)
            db.add(
                RoutingDecision(
                    id=f"dec-{i:02d}",
                    conversation_id=f"conv-{i}",
                    message_id=f"msg-{i}",
                    task_category="planning",
                    data_classification="PUBLIC",
                    selected_profile="local-small",
                    provider="ollama",
                    model_name="small-v1",
                    decision_rule="RULE_ROUTINE_LOCAL",
                    cloud_approved=False,
                    fallback_occurred=False,
                    outcome="success",
                    created_at=ts,
                    metadata_json={
                        "policy_version": ROUTING_POLICY_VERSION,
                        "requested_profile": None,
                    },
                )
            )
        db.commit()

        window = collect_from_routing_decisions_window(db, limit=3)
        assert window.inspected_count == 3
        assert window.total_matching_count == 6
        assert window.truncated is True
        assert window.omitted_count == 3
        # Returned chronologically: dec-03, dec-04, dec-05 (newest 3 records)
        assert [r.decision_id for r in window.records] == ["dec-03", "dec-04", "dec-05"]

        # Respects since/until bounds
        bounded = collect_from_routing_decisions_window(
            db,
            since=base + timedelta(minutes=1),
            until=base + timedelta(minutes=3),
            limit=10,
        )
        assert bounded.truncated is False
        assert bounded.omitted_count == 0
        assert [r.decision_id for r in bounded.records] == ["dec-01", "dec-02", "dec-03"]

        # Rejects invalid limits explicitly
        with pytest.raises(ValueError, match="between 1 and"):
            collect_from_routing_decisions_window(db, limit=0)
        with pytest.raises(ValueError, match="between 1 and"):
            collect_from_routing_decisions_window(db, limit=MAX_COLLECTION_LIMIT + 1)


# ---------------------------------------------------------------------------
# 2. Policy version persistence & never fabricating legacy versions
# ---------------------------------------------------------------------------


def test_missing_policy_version_never_fabricated_and_writer_metadata_allowlisted() -> None:
    service = RoutingService()
    decision = service.resolve_route(
        task_category="general_chat",
        data_classification="PUBLIC",
        requested_profile="local-small",
    )
    assert decision.policy_version == ROUTING_POLICY_VERSION
    assert decision.requested_profile == "local-small"
    meta = build_routing_metadata(decision)
    assert meta["policy_version"] == ROUTING_POLICY_VERSION
    assert meta["requested_profile"] == "local-small"
    assert "prompt" not in meta
    assert "content" not in meta

    SessionLocal = _make_session_factory()
    with SessionLocal() as db:
        db.add(
            RoutingDecision(
                id="dec-legacy",
                conversation_id="conv-legacy",
                message_id="msg-legacy",
                task_category="general_chat",
                data_classification="PUBLIC",
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                decision_rule="RULE_ROUTINE_LOCAL",
                cloud_approved=False,
                fallback_occurred=False,
                outcome="success",
                metadata_json=None,
            )
        )
        db.add(
            RoutingDecision(
                id="dec-versioned",
                conversation_id="conv-ver",
                message_id="msg-ver",
                task_category="general_chat",
                data_classification="PUBLIC",
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                decision_rule="RULE_ROUTINE_LOCAL",
                cloud_approved=False,
                fallback_occurred=False,
                outcome="success",
                metadata_json=meta,
            )
        )
        db.commit()

        window = collect_from_routing_decisions_window(db)
        by_id = {r.decision_id: r for r in window.records}
        assert by_id["dec-legacy"].policy_version is None
        assert by_id["dec-legacy"].requested_profile_known is False
        assert by_id["dec-versioned"].policy_version == ROUTING_POLICY_VERSION
        assert by_id["dec-versioned"].requested_profile_known is True

        validator = EvidenceValidator()
        results = {r.evidence.decision_id: r for r in validator.validate_batch(window.records)}
        assert results["dec-legacy"].status == EligibilityStatus.INELIGIBLE_MISSING_POLICY_VERSION
        assert results["dec-versioned"].status == EligibilityStatus.ELIGIBLE


# ---------------------------------------------------------------------------
# 3. Evidence validation gates (privacy, provenance, synthetic, tool isolation)
# ---------------------------------------------------------------------------


def test_evidence_validator_rejects_sensitive_secret_and_unknown_classifications() -> None:
    validator = EvidenceValidator()
    with pytest.raises(ValueError, match="cannot be permitted"):
        EvidenceValidator(allowed_classifications=frozenset({"SECRET"}))
    with pytest.raises(ValueError, match="Invalid allowed classification"):
        EvidenceValidator(allowed_classifications=frozenset({"TOP_SECRET"}))

    records = [
        _ev(1, data_classification="PUBLIC"),
        _ev(2, data_classification="INTERNAL"),
        _ev(3, data_classification="SENSITIVE"),
        _ev(4, data_classification="SECRET"),
        _ev(5, data_classification="UNKNOWN_LABEL"),
        _ev(6, data_classification=""),
    ]
    results = validator.validate_batch(records)
    assert [r.status for r in results] == [
        EligibilityStatus.ELIGIBLE,
        EligibilityStatus.ELIGIBLE,
        EligibilityStatus.INELIGIBLE_CLASSIFICATION,
        EligibilityStatus.INELIGIBLE_CLASSIFICATION,
        EligibilityStatus.INELIGIBLE_CLASSIFICATION,
        EligibilityStatus.INELIGIBLE_CLASSIFICATION,
    ]


def test_evidence_validator_provenance_duplicates_synthetic_and_stale_policy() -> None:
    validator = EvidenceValidator(allowed_policy_versions=frozenset({"routing-policy/2.0.0"}))

    records = [
        # Missing durable ID
        ExecutionEvidence(
            evidence_id="ev-no-id",
            source_type=EvidenceSourceType.ROUTING_DECISION,
            authoritative=True,
            task_category="planning",
            data_classification="PUBLIC",
            selected_profile="local-small",
            provider="ollama",
            model_name="qwen",
            outcome="success",
            policy_version="routing-policy/2.0.0",
            decision_rule="RULE_ROUTINE_LOCAL",
            cloud_approved=False,
            fallback_occurred=False,
            conversation_id="conv-1",
            message_id="msg-1",
            decision_id=None,
            execution_id=None,
        ),
        # Non-authoritative ephemeral trace
        _ev(
            2,
            source_type=EvidenceSourceType.EPHEMERAL_TRACE,
            authoritative=False,
            policy_version="routing-policy/2.0.0",
        ),
        # Valid v2 record
        _ev(3, decision_id="dec-dup", correlation_id="corr-a", policy_version="routing-policy/2.0.0"),
        # Contradictory correlation_id for same durable ID
        _ev(4, decision_id="dec-dup", correlation_id="corr-b", policy_version="routing-policy/2.0.0"),
        # Exact duplicate of dec-dup
        _ev(5, decision_id="dec-dup", correlation_id="corr-a", policy_version="routing-policy/2.0.0"),
        # Synthetic run
        _ev(6, synthetic=True, policy_version="routing-policy/2.0.0"),
        # Stale policy version
        _ev(7, policy_version="routing-policy/1.0.0"),
        # Missing policy version
        _ev(8, policy_version=None),
        # Non-finite latency
        _ev(9, latency_ms=float("nan"), policy_version="routing-policy/2.0.0"),
        # Missing decision_rule
        _ev(10, decision_rule=None, policy_version="routing-policy/2.0.0"),
        # Missing cloud_approved
        _ev(11, cloud_approved=None, policy_version="routing-policy/2.0.0"),
        # Missing fallback_occurred
        _ev(12, fallback_occurred=None, policy_version="routing-policy/2.0.0"),
        # Missing conversation_id (cannot establish independent sample)
        ExecutionEvidence(
            evidence_id="ev-no-conv",
            source_type=EvidenceSourceType.ROUTING_DECISION,
            authoritative=True,
            task_category="planning",
            data_classification="PUBLIC",
            selected_profile="local-small",
            provider="ollama",
            model_name="qwen",
            outcome="success",
            policy_version="routing-policy/2.0.0",
            decision_rule="RULE_ROUTINE_LOCAL",
            cloud_approved=False,
            fallback_occurred=False,
            decision_id="dec-no-conv",
            conversation_id=None,
            message_id="msg-no-conv",
        ),
    ]
    results = validator.validate_batch(records)
    assert [r.status for r in results] == [
        EligibilityStatus.INELIGIBLE_PROVENANCE,
        EligibilityStatus.INELIGIBLE_NON_AUTHORITATIVE,
        EligibilityStatus.ELIGIBLE,
        EligibilityStatus.INELIGIBLE_PROVENANCE,
        EligibilityStatus.INELIGIBLE_DUPLICATE,
        EligibilityStatus.INELIGIBLE_SYNTHETIC,
        EligibilityStatus.INELIGIBLE_STALE_POLICY,
        EligibilityStatus.INELIGIBLE_MISSING_POLICY_VERSION,
        EligibilityStatus.INELIGIBLE_INCOMPLETE,
        EligibilityStatus.INELIGIBLE_INCOMPLETE,
        EligibilityStatus.INELIGIBLE_INCOMPLETE,
        EligibilityStatus.INELIGIBLE_INCOMPLETE,
        EligibilityStatus.INELIGIBLE_PROVENANCE,
    ]


def test_tool_execution_cannot_independently_create_routing_recommendations() -> None:
    SessionLocal = _make_session_factory()
    with SessionLocal() as db:
        for i in range(15):
            db.add(
                ToolExecution(
                    id=f"exec-{i}",
                    capability_id="core.calculator",
                    status="succeeded",
                    verification_status="passed",
                    input_json={"expression": "1+1"},
                    input_digest=f"digest-{i}",
                    data_classification="PUBLIC",
                )
            )
        db.commit()

        tx_window = collect_from_tool_executions_window(db)
        assert tx_window.inspected_count == 15
        # No pseudo-route fields or fabricated policy version
        assert tx_window.records[0].selected_profile is None
        assert tx_window.records[0].provider is None
        assert tx_window.records[0].model_name is None
        assert tx_window.records[0].policy_version is None

        advisor = RoutingPolicyAdvisor(
            evaluator=RouteEvaluator(min_samples_per_route=5, min_success_rate_delta=0.05)
        )
        artifact = advisor.evaluate_from_db(db, include_tool_executions=True)
        assert artifact.total_records_inspected == 15
        assert artifact.total_eligible_records == 0
        assert (
            artifact.ineligible_counts[EligibilityStatus.INELIGIBLE_UNCORRELATED_CAPABILITY.value]
            == 15
        )
        assert len(artifact.recommendations) == 0


# ---------------------------------------------------------------------------
# 4. Cohort compatibility & selection bias isolation
# ---------------------------------------------------------------------------


def test_cohort_isolation_prevents_cross_rule_approval_and_fallback_comparisons() -> None:
    evaluator = RouteEvaluator(min_samples_per_route=10, min_success_rate_delta=0.10)
    advisor = RoutingPolicyAdvisor(evaluator=evaluator)

    records: list[ExecutionEvidence] = []
    # 12 failed RULE_ROUTINE_LOCAL (cloud_approved=False)
    for i in range(12):
        records.append(
            _ev(
                i,
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                decision_rule="RULE_ROUTINE_LOCAL",
                cloud_approved=False,
                fallback_occurred=False,
                outcome="failed",
            )
        )
    # 12 succeeded RULE_CLOUD_ELIGIBLE_APPROVED (cloud_approved=True)
    for i in range(12):
        records.append(
            _ev(
                100 + i,
                selected_profile="cloud-strong",
                provider="cloud",
                model_name="strong-v1",
                decision_rule="RULE_CLOUD_ELIGIBLE_APPROVED",
                cloud_approved=True,
                fallback_occurred=False,
                outcome="success",
            )
        )
    # 12 failed fallback decisions under RULE_CLOUD_ELIGIBLE_APPROVED (fallback_occurred=True)
    for i in range(12):
        records.append(
            _ev(
                200 + i,
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                decision_rule="RULE_CLOUD_ELIGIBLE_APPROVED",
                cloud_approved=True,
                fallback_occurred=True,
                outcome="failed",
            )
        )

    agg = evaluator.aggregate(EvidenceValidator().validate_batch(records))
    assert len(agg) == 3

    # Direct compare_routes across incompatible cohorts must fail closed
    cohort_list = list(agg.values())
    incompat = evaluator.compare_routes(cohort_list[0][0], cohort_list[1][0])
    assert incompat.outcome == ComparisonOutcome.INCOMPATIBLE_COHORT

    # Advisor produces zero recommendations because no cohort has two comparable routes
    artifact = advisor.evaluate_evidence(records)
    assert len(artifact.recommendations) == 0


# ---------------------------------------------------------------------------
# 5. Baseline selection & no silent fallback
# ---------------------------------------------------------------------------


def test_baseline_missing_or_invalid_override_never_falls_back_to_most_frequent() -> None:
    cohort = _cohort()
    evaluator = RouteEvaluator(min_samples_per_route=10, min_success_rate_delta=0.10)
    records: list[ExecutionEvidence] = []
    for i in range(20):
        records.append(
            _ev(
                i,
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                outcome="success" if i in (0, 15) else "failed",
            )
        )
    for i in range(15):
        records.append(
            _ev(
                100 + i,
                selected_profile="cloud-strong",
                provider="cloud",
                model_name="strong-v1",
                outcome="success",
            )
        )

    advisor = RoutingPolicyAdvisor(evaluator=evaluator)

    # No baseline override supplied -> withheld, NOT silently using highest-count route
    no_base = advisor.evaluate_evidence(records)
    assert len(no_base.recommendations) == 0
    assert any("no explicit validated baseline" in r for r in no_base.withheld_reasons)

    # Invalid baseline override supplied -> withheld, NOT silently falling back
    bad_base = advisor.evaluate_evidence(
        records,
        baseline_overrides={cohort: "nonexistent:route/model"},
    )
    assert len(bad_base.recommendations) == 0
    assert any("refusing silent fallback" in r for r in bad_base.withheld_reasons)

    # Valid explicit baseline override -> produces non-activating recommendation
    good_base = advisor.evaluate_evidence(
        records,
        baseline_overrides={cohort: "local-small:ollama/small-v1"},
    )
    assert len(good_base.recommendations) == 1
    assert good_base.recommendations[0].baseline_route.model_name == "small-v1"
    assert good_base.recommendations[0].candidate_route.model_name == "strong-v1"


# ---------------------------------------------------------------------------
# 6. Statistical sample independence (multi-step messages)
# ---------------------------------------------------------------------------


def test_multistep_message_collapsed_into_single_independent_observation() -> None:
    evaluator = RouteEvaluator(min_samples_per_route=5, min_success_rate_delta=0.10)
    validator = EvidenceValidator()

    records: list[ExecutionEvidence] = []
    # 10 rows for route A, all from only 2 unique messages -> effective sample_count = 2
    for i in range(10):
        msg_id = "msg-A1" if i < 5 else "msg-A2"
        # msg-A2 has one failed step among successes -> conservative cluster outcome = failure
        outcome = "failed" if i == 7 else "success"
        records.append(
            _ev(
                i,
                conversation_id="conv-A",
                message_id=msg_id,
                step_index=i % 5,
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                outcome=outcome,
            )
        )

    agg = evaluator.aggregate(validator.validate_batch(records))
    st = agg[_cohort()][0]
    assert st.raw_record_count == 10
    assert st.sample_count == 2
    assert st.success_count == 1
    assert st.failure_count == 1
    assert len(st.evidence_ids) == 10


# ---------------------------------------------------------------------------
# 7. Provenance completeness, truncation visibility & immutable artifacts
# ---------------------------------------------------------------------------


def test_provenance_truncation_withholds_recommendation_and_artifact_is_immutable() -> None:
    cohort = _cohort()
    records: list[ExecutionEvidence] = []
    for i in range(12):
        records.append(
            _ev(
                i,
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                outcome="failed",
            )
        )
        records.append(
            _ev(
                100 + i,
                selected_profile="cloud-strong",
                provider="cloud",
                model_name="strong-v1",
                outcome="success",
            )
        )

    # Cap evidence_ids_per_route below route sample size -> incomplete provenance
    advisor_cap = RoutingPolicyAdvisor(
        evaluator=RouteEvaluator(
            min_samples_per_route=10,
            min_success_rate_delta=0.10,
            max_evidence_ids_per_route=5,
        )
    )
    artifact_incomp = advisor_cap.evaluate_evidence(
        records,
        baseline_overrides={cohort: "local-small:ollama/small-v1"},
    )
    assert artifact_incomp.provenance_complete is False
    assert len(artifact_incomp.recommendations) == 0
    assert artifact_incomp.rejected_comparisons[0].outcome == ComparisonOutcome.INCOMPLETE_PROVENANCE

    # Collection truncation withholds recommendations
    advisor_ok = RoutingPolicyAdvisor(
        evaluator=RouteEvaluator(min_samples_per_route=10, min_success_rate_delta=0.10)
    )
    artifact_trunc = advisor_ok.evaluate_evidence(
        records,
        baseline_overrides={cohort: "local-small:ollama/small-v1"},
        collection_truncated=True,
        omitted_record_count=5,
        total_matching_records=29,
    )
    assert artifact_trunc.collection_truncated is True
    assert artifact_trunc.omitted_record_count == 5
    assert len(artifact_trunc.recommendations) == 0
    assert artifact_trunc.rejected_comparisons[0].outcome == ComparisonOutcome.TRUNCATED_EVALUATION

    # Validation truncation is visible and withholds recommendations
    advisor_val_trunc = RoutingPolicyAdvisor(
        validator=EvidenceValidator(max_records=10),
        evaluator=RouteEvaluator(min_samples_per_route=2, min_success_rate_delta=0.10),
    )
    artifact_val = advisor_val_trunc.evaluate_evidence(
        records,
        baseline_overrides={cohort: "local-small:ollama/small-v1"},
    )
    assert artifact_val.evaluation_truncated is True
    assert artifact_val.omitted_record_count == 14
    assert len(artifact_val.recommendations) == 0

    # Frozen artifact ineligible_counts cannot be mutated by callers
    with pytest.raises(TypeError):
        artifact_incomp.ineligible_counts["tampered"] = 99  # type: ignore[index]


# ---------------------------------------------------------------------------
# 8. Determinism, drift, non-mutation & end-to-end DB governance
# ---------------------------------------------------------------------------


def test_advisor_deterministic_digest_changes_with_new_evidence_and_never_mutates_policy() -> None:
    cohort = _cohort()
    evaluator = RouteEvaluator(min_samples_per_route=10, min_success_rate_delta=0.10)
    advisor = RoutingPolicyAdvisor(evaluator=evaluator)

    records: list[ExecutionEvidence] = []
    for i in range(12):
        records.append(
            _ev(
                i,
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                outcome="success" if i < 1 else "failed",
            )
        )
        records.append(
            _ev(
                100 + i,
                selected_profile="cloud-strong",
                provider="cloud",
                model_name="strong-v1",
                outcome="success",
            )
        )

    routing_service = RoutingService()
    before = routing_service.resolve_route(task_category="planning", data_classification="PUBLIC")

    art1 = advisor.evaluate_evidence(
        records,
        baseline_overrides={cohort: "local-small:ollama/small-v1"},
    )
    assert art1.requires_human_approval is True
    assert art1.auto_apply_permitted is False
    assert art1.provenance_complete is True
    assert len(art1.recommendations) == 1
    rec1 = art1.recommendations[0]
    assert rec1.status == ProposalStatus.PROPOSED_PENDING_REVIEW
    assert rec1.auto_apply_permitted is False
    assert len(rec1.evidence_ids) == 24
    assert len(rec1.provenance_digest) == 64

    # RoutingService is untouched
    after = routing_service.resolve_route(task_category="planning", data_classification="PUBLIC")
    assert before.selected_profile == after.selected_profile
    assert before.model_name == after.model_name
    assert before.decision_rule == after.decision_rule

    # Re-evaluating exact same window deduplicates in-process
    art_dup = advisor.evaluate_evidence(
        records,
        baseline_overrides={cohort: "local-small:ollama/small-v1"},
    )
    assert len(art_dup.recommendations) == 0

    # Adding new evidence produces a distinct provenance digest and recommendation
    extended = list(records)
    extended.append(
        _ev(
            200,
            selected_profile="cloud-strong",
            provider="cloud",
            model_name="strong-v1",
            outcome="success",
        )
    )
    art2 = advisor.evaluate_evidence(
        extended,
        baseline_overrides={cohort: "local-small:ollama/small-v1"},
    )
    assert len(art2.recommendations) == 1
    assert art2.recommendations[0].provenance_digest != rec1.provenance_digest
    assert len(art2.recommendations[0].evidence_ids) == 25


def test_evaluator_wilson_bounds_drift_and_bounded_cohorts() -> None:
    lo, hi = wilson_score_interval(0, 0)
    assert (lo, hi) == (0.0, 0.0)
    lo_10, hi_10 = wilson_score_interval(8, 10)
    assert 0.0 < lo_10 < 0.8 < hi_10 < 1.0

    validator = EvidenceValidator()
    evaluator = RouteEvaluator(min_samples_per_route=10, drift_threshold=0.20, max_cohorts=2)
    base_time = datetime(2026, 12, 1, tzinfo=timezone.utc)
    records: list[ExecutionEvidence] = []
    for i in range(20):
        records.append(
            _ev(
                i,
                selected_profile="local-small",
                model_name="m1",
                outcome="success",
                occurred_at=base_time + timedelta(minutes=i),
            )
        )
        records.append(
            _ev(
                100 + i,
                selected_profile="cloud-strong",
                model_name="m2",
                outcome="success" if i < 10 else "failed",
                occurred_at=base_time + timedelta(minutes=i),
            )
        )
    for c_idx in range(3):
        records.append(_ev(300 + c_idx, task_category=f"cat-{c_idx}"))

    report = evaluator.aggregate_with_report(validator.validate_batch(records))
    assert len(report.cohorts) == 2
    assert report.truncated is True
    assert report.omitted_cohort_count == 2

    st_by_model = {s.route.model_name: s for s in report.cohorts[_cohort()]}
    assert st_by_model["m2"].drift_detected is True
    comp = evaluator.compare_routes(st_by_model["m1"], st_by_model["m2"])
    assert comp.outcome in (ComparisonOutcome.INCONCLUSIVE_OVERLAP, ComparisonOutcome.NO_IMPROVEMENT)


def test_ephemeral_trace_collector_remains_non_authoritative() -> None:
    advisor = RoutingPolicyAdvisor()
    bus = EventBus()
    collector = TraceCollector()
    collector.attach(bus)
    bus.publish(PicoEventType.EXECUTION_SUBMITTED, correlation_id="c-1", execution_id="e-1")
    ephemeral = advisor.summarize_ephemeral_observations(collector)
    assert ephemeral["authoritative"] is False
    assert ephemeral["retained_traces"] == 1
