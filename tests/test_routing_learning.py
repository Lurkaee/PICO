"""Tests for OJ-PICO-03: governed, trace-driven routing-policy learning."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from pico.db.base import Base
from pico.learning import (
    CohortKey,
    ComparisonOutcome,
    EligibilityStatus,
    EvidenceSourceType,
    EvidenceValidator,
    ExecutionEvidence,
    ProposalStatus,
    RouteEvaluator,
    RoutingPolicyAdvisor,
    wilson_score_interval,
)
from pico.models.routing_decision import RoutingDecision
from pico.models.tool_execution import ToolExecution
from pico.observability import EventBus, PicoEventType, TraceCollector
from pico.services.routing_service import RoutingService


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
    task_category: str = "planning",
    data_classification: str = "PUBLIC",
    selected_profile: str = "local-small",
    provider: str = "ollama",
    model_name: str = "qwen2.5:7b",
    outcome: str = "success",
    policy_version: str = "v1",
    verification_status: str | None = None,
    latency_ms: float | None = 120.0,
    synthetic: bool = False,
    decision_id: str | None = None,
    execution_id: str | None = None,
    correlation_id: str | None = None,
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
        verification_status=verification_status,
        latency_ms=latency_ms,
        synthetic=synthetic,
        decision_id=decision_id if decision_id is not None else f"dec-{idx}",
        execution_id=execution_id,
        correlation_id=correlation_id,
        occurred_at=occurred_at,
    )


# ---------------------------------------------------------------------------
# Evidence validation tests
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
    validator = EvidenceValidator(allowed_policy_versions=frozenset({"v2"}))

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
            policy_version="v2",
            decision_id=None,
            execution_id=None,
        ),
        # Non-authoritative ephemeral trace
        _ev(2, source_type=EvidenceSourceType.EPHEMERAL_TRACE, authoritative=False, policy_version="v2"),
        # Valid v2 record
        _ev(3, decision_id="dec-dup", correlation_id="corr-a", policy_version="v2"),
        # Contradictory correlation_id for same durable ID
        _ev(4, decision_id="dec-dup", correlation_id="corr-b", policy_version="v2"),
        # Exact duplicate of dec-dup
        _ev(5, decision_id="dec-dup", correlation_id="corr-a", policy_version="v2"),
        # Synthetic run
        _ev(6, synthetic=True, policy_version="v2"),
        # Stale policy version
        _ev(7, policy_version="v1"),
        # Non-finite latency
        _ev(8, latency_ms=float("nan"), policy_version="v2"),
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
        EligibilityStatus.INELIGIBLE_INCOMPLETE,
    ]


def test_evidence_validator_outcomes_and_verification_gating() -> None:
    validator = EvidenceValidator()
    records = [
        _ev(1, outcome="cancelled"),
        _ev(2, outcome="awaiting_approval"),
        _ev(3, outcome="approval_denied"),
        _ev(4, outcome="verification_failed"),
        # Unverified ToolExecution cannot influence positive recommendations
        _ev(
            5,
            source_type=EvidenceSourceType.TOOL_EXECUTION,
            outcome="succeeded",
            verification_status="pending",
            decision_id=None,
            execution_id="exec-5",
        ),
        # Verified ToolExecution is eligible positive
        _ev(
            6,
            source_type=EvidenceSourceType.TOOL_EXECUTION,
            outcome="succeeded",
            verification_status="passed",
            decision_id=None,
            execution_id="exec-6",
        ),
        # Trustworthy failure & timeout are negative-eligible
        _ev(7, outcome="failed"),
        _ev(8, outcome="timed_out"),
    ]
    results = validator.validate_batch(records)
    assert results[0].status == EligibilityStatus.INELIGIBLE_OUTCOME
    assert results[1].status == EligibilityStatus.INELIGIBLE_OUTCOME
    assert results[2].status == EligibilityStatus.INELIGIBLE_OUTCOME
    assert results[3].status == EligibilityStatus.INELIGIBLE_UNVERIFIED
    assert results[4].status == EligibilityStatus.INELIGIBLE_UNVERIFIED
    assert results[5].is_eligible and results[5].positive_eligible
    assert results[6].is_eligible and results[6].negative_eligible and not results[6].positive_eligible
    assert results[7].is_eligible and results[7].negative_eligible and not results[7].positive_eligible


# ---------------------------------------------------------------------------
# Aggregation, statistical evaluation, and cohort safety
# ---------------------------------------------------------------------------


def test_evaluator_empty_insufficient_incompatible_and_wilson_overlap() -> None:
    validator = EvidenceValidator()
    evaluator = RouteEvaluator(min_samples_per_route=10, min_success_rate_delta=0.05)

    # Empty set
    assert evaluator.aggregate([]) == {}

    # Wilson bounds sanity
    lo, hi = wilson_score_interval(0, 0)
    assert (lo, hi) == (0.0, 0.0)
    lo_10, hi_10 = wilson_score_interval(8, 10)
    assert 0.0 < lo_10 < 0.8 < hi_10 < 1.0

    # Insufficient samples (only 5 per route)
    small = [
        *[_ev(i, selected_profile="local-small", model_name="m1", outcome="failed") for i in range(5)],
        *[_ev(100 + i, selected_profile="cloud-strong", model_name="m2", outcome="success") for i in range(5)],
    ]
    agg_small = evaluator.aggregate(validator.validate_batch(small))
    cohort = CohortKey("planning", "PUBLIC", "v1")
    stats_list = agg_small[cohort]
    comp_small = evaluator.compare_routes(stats_list[0], stats_list[1])
    assert comp_small.outcome == ComparisonOutcome.INSUFFICIENT_EVIDENCE

    # Incompatible cohorts cannot be compared
    other_cohort_ev = [
        _ev(200 + i, data_classification="INTERNAL", selected_profile="local-small", model_name="m3")
        for i in range(10)
    ]
    agg_other = evaluator.aggregate(validator.validate_batch(other_cohort_ev))
    other_stats = agg_other[CohortKey("planning", "INTERNAL", "v1")][0]
    incompat = evaluator.compare_routes(stats_list[0], other_stats)
    assert incompat.outcome == ComparisonOutcome.INCOMPATIBLE_COHORT


def test_evaluator_drift_detection_and_bounded_cohorts() -> None:
    validator = EvidenceValidator()
    evaluator = RouteEvaluator(min_samples_per_route=10, drift_threshold=0.20, max_cohorts=2)

    base_time = datetime(2026, 12, 1, tzinfo=timezone.utc)
    records: list[ExecutionEvidence] = []
    # Baseline: 20 successes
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
    # Candidate with severe temporal drift: first 10 succeed, next 10 fail
    for i in range(20):
        records.append(
            _ev(
                100 + i,
                selected_profile="cloud-strong",
                model_name="m2",
                outcome="success" if i < 10 else "failed",
                occurred_at=base_time + timedelta(minutes=i),
            )
        )
    # Extra cohorts to verify max_cohorts=2 bound
    for c_idx in range(3):
        records.append(_ev(300 + c_idx, task_category=f"cat-{c_idx}"))

    agg = evaluator.aggregate(validator.validate_batch(records))
    assert len(agg) == 2
    cohort = CohortKey("planning", "PUBLIC", "v1")
    st_by_model = {s.route.model_name: s for s in agg[cohort]}
    assert st_by_model["m2"].drift_detected is True
    comp = evaluator.compare_routes(st_by_model["m1"], st_by_model["m2"])
    assert comp.outcome in (ComparisonOutcome.INCONCLUSIVE_OVERLAP, ComparisonOutcome.NO_IMPROVEMENT)


# ---------------------------------------------------------------------------
# Recommendation generation, deduplication, and governance non-mutation
# ---------------------------------------------------------------------------


def test_advisor_generates_non_activating_recommendations_and_deduplicates() -> None:
    validator = EvidenceValidator()
    evaluator = RouteEvaluator(min_samples_per_route=12, min_success_rate_delta=0.10)
    advisor = RoutingPolicyAdvisor(validator=validator, evaluator=evaluator)

    records: list[ExecutionEvidence] = []
    # Baseline (most used: 20 samples, 4/20 = 20% success)
    for i in range(20):
        records.append(
            _ev(
                i,
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                outcome="success" if i < 4 else "failed",
            )
        )
    # Candidate (15 samples, 14/15 = 93.3% success -> clearly separated Wilson CIs)
    for i in range(15):
        records.append(
            _ev(
                100 + i,
                selected_profile="cloud-strong",
                provider="cloud",
                model_name="strong-v1",
                outcome="success" if i < 14 else "failed",
            )
        )

    routing_service = RoutingService()
    before_decision = routing_service.resolve_route(
        task_category="planning",
        data_classification="PUBLIC",
    )

    artifact1 = advisor.evaluate_evidence(records)
    assert artifact1.requires_human_approval is True
    assert artifact1.auto_apply_permitted is False
    assert len(artifact1.recommendations) == 1
    rec = artifact1.recommendations[0]
    assert rec.status == ProposalStatus.PROPOSED_PENDING_REVIEW
    assert rec.auto_apply_permitted is False
    assert rec.candidate_route.model_name == "strong-v1"
    assert rec.baseline_route.model_name == "small-v1"
    assert len(rec.evidence_ids) == 35
    assert rec.provenance_digest

    # Active RoutingService behavior is completely unchanged
    after_decision = routing_service.resolve_route(
        task_category="planning",
        data_classification="PUBLIC",
    )
    assert before_decision.selected_profile == after_decision.selected_profile
    assert before_decision.model_name == after_decision.model_name
    assert before_decision.decision_rule == after_decision.decision_rule

    # Re-evaluating the exact same evidence window does not emit duplicate recommendations
    artifact2 = advisor.evaluate_evidence(records)
    assert len(artifact2.recommendations) == 0


def test_advisor_db_integration_and_ephemeral_trace_isolation() -> None:
    SessionLocal = _make_session_factory()
    advisor = RoutingPolicyAdvisor(
        evaluator=RouteEvaluator(min_samples_per_route=10, min_success_rate_delta=0.10)
    )

    with SessionLocal() as db:
        # Insert 12 failed local-small and 12 succeeded cloud-strong PUBLIC RoutingDecisions
        for i in range(12):
            db.add(
                RoutingDecision(
                    id=f"dec-base-{i}",
                    task_category="planning",
                    data_classification="PUBLIC",
                    selected_profile="local-small",
                    provider="ollama",
                    model_name="small-v1",
                    decision_rule="RULE_LOCAL",
                    outcome="success" if i in (2, 8) else "error",
                    latency_ms=250.0,
                )
            )
            db.add(
                RoutingDecision(
                    id=f"dec-cand-{i}",
                    task_category="planning",
                    data_classification="PUBLIC",
                    selected_profile="cloud-strong",
                    provider="cloud",
                    model_name="strong-v1",
                    decision_rule="RULE_CLOUD",
                    outcome="success",
                    latency_ms=110.0,
                )
            )
        # Insert a SECRET record that must be excluded
        db.add(
            RoutingDecision(
                id="dec-secret-1",
                task_category="planning",
                data_classification="SECRET",
                selected_profile="local-small",
                provider="ollama",
                model_name="small-v1",
                decision_rule="RULE_SECRET_LOCAL_PIN",
                outcome="success",
                error_message="must-never-appear",
            )
        )
        # Insert an unverified ToolExecution that must be excluded
        db.add(
            ToolExecution(
                id="exec-unver-1",
                capability_id="core.calculator",
                status="succeeded",
                verification_status="pending",
                input_json={"expression": "1+1"},
                input_digest="abc",
                data_classification="PUBLIC",
            )
        )
        db.commit()

        artifact = advisor.evaluate_from_db(db, include_tool_executions=True)
        assert artifact.total_records_inspected == 26
        assert artifact.total_eligible_records == 24
        assert artifact.ineligible_counts[EligibilityStatus.INELIGIBLE_CLASSIFICATION.value] == 1
        assert artifact.ineligible_counts[EligibilityStatus.INELIGIBLE_UNVERIFIED.value] == 1
        assert len(artifact.recommendations) == 1
        assert "must-never-appear" not in repr(artifact)

    # Ephemeral TraceCollector summary is strictly non-authoritative
    bus = EventBus()
    collector = TraceCollector()
    collector.attach(bus)
    bus.publish(PicoEventType.EXECUTION_SUBMITTED, correlation_id="c-1", execution_id="e-1")
    ephemeral = advisor.summarize_ephemeral_observations(collector)
    assert ephemeral["authoritative"] is False
    assert ephemeral["retained_traces"] == 1
