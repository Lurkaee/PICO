"""Recommendation generation and non-mutating governance handoff for OJ-PICO-03."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy.orm import Session

from pico.learning.evaluator import RouteEvaluator
from pico.learning.evidence import (
    EvidenceValidator,
    collect_from_routing_decisions_window,
    collect_from_tool_executions_window,
)
from pico.learning.models import (
    CohortKey,
    ComparisonOutcome,
    ExecutionEvidence,
    GovernanceHandoffArtifact,
    ProposalStatus,
    RouteCohortStats,
    RouteComparison,
    RoutingPolicyRecommendation,
)
from pico.observability.trace_collector import TraceCollector

_DEFAULT_LIMITATIONS: tuple[str, ...] = (
    "Observational comparison only: counterfactual replay against live models is not performed.",
    "RoutingDecision records do not persist hardware/runtime context or human quality ratings.",
    (
        "Static deterministic RoutingService assigns one rule/route per input condition; "
        "historical logs rarely contain apples-to-apples alternative routes within the same "
        "compatibility cohort."
    ),
    "SENSITIVE and SECRET records are excluded by default; recommendations apply only to eligible cohorts.",
    "In-process digest deduplication (_seen_digests) does not persist across process restarts.",
    "Proposals are non-activating and require explicit human governance approval before any RoutingService change.",
)


def _compute_provenance_digest(
    cohort: CohortKey,
    baseline: RouteCohortStats,
    candidate: RouteCohortStats,
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> str:
    payload = {
        "cohort": {
            "task_category": cohort.task_category,
            "data_classification": cohort.data_classification,
            "policy_version": cohort.policy_version,
            "decision_rule": cohort.decision_rule,
            "cloud_approved": cohort.cloud_approved,
            "fallback_occurred": cohort.fallback_occurred,
            "requested_profile": cohort.requested_profile,
        },
        "window": {
            "start": window_start.isoformat() if window_start is not None else None,
            "end": window_end.isoformat() if window_end is not None else None,
        },
        "baseline": {
            "route": baseline.route.label(),
            "sample_count": baseline.sample_count,
            "success_count": baseline.success_count,
            "failure_count": baseline.failure_count,
            "timeout_count": baseline.timeout_count,
            "raw_record_count": baseline.raw_record_count,
            "evidence_ids": sorted(baseline.evidence_ids),
        },
        "candidate": {
            "route": candidate.route.label(),
            "sample_count": candidate.sample_count,
            "success_count": candidate.success_count,
            "failure_count": candidate.failure_count,
            "timeout_count": candidate.timeout_count,
            "raw_record_count": candidate.raw_record_count,
            "evidence_ids": sorted(candidate.evidence_ids),
        },
    }
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class RoutingPolicyAdvisor:
    """Offline, non-mutating trace-driven routing-policy recommendation advisor.

    Note: ``_seen_digests`` provides **in-process** deduplication only; it is
    not durable across process restarts.
    """

    def __init__(
        self,
        *,
        validator: EvidenceValidator | None = None,
        evaluator: RouteEvaluator | None = None,
        max_recommendations: int = 32,
    ) -> None:
        if max_recommendations < 1:
            raise ValueError("max_recommendations must be >= 1")
        self._validator = validator or EvidenceValidator()
        self._evaluator = evaluator or RouteEvaluator()
        self._max_recommendations = max_recommendations
        # In-process deduplication only; not persisted across restarts.
        self._seen_digests: set[str] = set()

    @property
    def max_recommendations(self) -> int:
        return self._max_recommendations

    def evaluate_evidence(
        self,
        records: Iterable[ExecutionEvidence],
        *,
        baseline_overrides: dict[CohortKey, str] | None = None,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
        collection_truncated: bool = False,
        omitted_record_count: int | None = None,
        total_matching_records: int | None = None,
    ) -> GovernanceHandoffArtifact:
        """Validate, aggregate, compare, and package non-activating routing recommendations."""
        validation_batch = self._validator.validate_batch_with_report(records)
        validated = validation_batch.results

        ineligible_counts: dict[str, int] = {}
        eligible_count = 0
        for res in validated:
            if res.is_eligible:
                eligible_count += 1
            else:
                key = res.status.value
                ineligible_counts[key] = ineligible_counts.get(key, 0) + 1

        agg_report = self._evaluator.aggregate_with_report(validated)
        aggregated = agg_report.cohorts

        recommendations: list[RoutingPolicyRecommendation] = []
        rejected_comparisons: list[RouteComparison] = []
        drift_warnings: list[str] = []
        withheld_reasons: list[str] = []

        evaluation_truncated = validation_batch.truncated or agg_report.truncated
        provenance_complete = True
        total_omitted_records = omitted_record_count
        if validation_batch.truncated:
            total_omitted_records = (omitted_record_count or 0) + validation_batch.omitted_count
            withheld_reasons.append(
                f"Validation truncated at max_records={validation_batch.limit}; "
                f"{validation_batch.omitted_count} record(s) omitted."
            )
        if collection_truncated:
            withheld_reasons.append(
                "Collection was truncated by the query limit; withholding recommendations "
                "because the requested evaluation window is incomplete."
            )
        if agg_report.truncated:
            withheld_reasons.append(
                f"Evaluation truncated at max_cohorts={self._evaluator.max_cohorts}; "
                f"{agg_report.omitted_cohort_count} cohort(s) omitted."
            )

        recommendations_blocked_by_truncation = collection_truncated or validation_batch.truncated

        for cohort, route_stats in aggregated.items():
            for st in route_stats:
                if not st.provenance_complete:
                    provenance_complete = False
                    withheld_reasons.append(
                        f"Incomplete evidence provenance in cohort {cohort.label()} "
                        f"for {st.route.label()}: {st.omitted_evidence_count} evidence ID(s) omitted."
                    )
                if st.drift_detected and st.drift_delta is not None:
                    drift_warnings.append(
                        f"Drift detected in cohort {cohort.label()} "
                        f"for {st.route.label()}: delta={st.drift_delta:+.2f}"
                    )

            if len(route_stats) < 2:
                continue

            baseline, baseline_error = self._select_baseline(
                cohort, route_stats, baseline_overrides
            )
            if baseline is None:
                withheld_reasons.append(baseline_error or f"No valid baseline for cohort {cohort.label()}.")
                continue

            for candidate in route_stats:
                if candidate.route == baseline.route:
                    continue

                if recommendations_blocked_by_truncation:
                    rejected_comparisons.append(
                        RouteComparison(
                            cohort=cohort,
                            baseline=baseline,
                            candidate=candidate,
                            outcome=ComparisonOutcome.TRUNCATED_EVALUATION,
                            success_rate_delta=candidate.success_rate - baseline.success_rate,
                            ci_separated=False,
                            rationale=(
                                "Withholding comparison because collection or validation "
                                "did not cover the complete requested evaluation window."
                            ),
                            uncertainty_notes=tuple(withheld_reasons),
                        )
                    )
                    continue

                comparison = self._evaluator.compare_routes(baseline, candidate)
                if comparison.outcome != ComparisonOutcome.RECOMMENDED:
                    rejected_comparisons.append(comparison)
                    continue

                digest = _compute_provenance_digest(
                    cohort,
                    baseline,
                    candidate,
                    window_start=window_start,
                    window_end=window_end,
                )
                if digest in self._seen_digests:
                    continue
                if len(recommendations) >= self._max_recommendations:
                    evaluation_truncated = True
                    withheld_reasons.append(
                        f"Recommendation count capped at max_recommendations={self._max_recommendations}."
                    )
                    break
                self._seen_digests.add(digest)

                combined_ids = tuple(
                    dict.fromkeys((*baseline.evidence_ids, *candidate.evidence_ids))
                )
                recommendations.append(
                    RoutingPolicyRecommendation(
                        recommendation_id=f"rec_{digest[:12]}",
                        cohort=cohort,
                        baseline_route=baseline.route,
                        candidate_route=candidate.route,
                        comparison=comparison,
                        rationale=comparison.rationale,
                        uncertainty_summary="; ".join(comparison.uncertainty_notes),
                        limitations=_DEFAULT_LIMITATIONS,
                        evidence_ids=combined_ids,
                        provenance_digest=digest,
                        window_start=window_start,
                        window_end=window_end,
                        status=ProposalStatus.PROPOSED_PENDING_REVIEW,
                        auto_apply_permitted=False,
                    )
                )

        return GovernanceHandoffArtifact(
            artifact_id=f"gov_{uuid.uuid4().hex[:12]}",
            generated_at=datetime.now(timezone.utc),
            target_policy_authority="pico.services.routing_service.RoutingService",
            requires_human_approval=True,
            auto_apply_permitted=False,
            recommendations=tuple(recommendations),
            rejected_comparisons=tuple(rejected_comparisons),
            ineligible_counts=ineligible_counts,
            total_records_inspected=len(validated),
            total_eligible_records=eligible_count,
            drift_warnings=tuple(drift_warnings),
            limitations=_DEFAULT_LIMITATIONS,
            collection_truncated=collection_truncated,
            evaluation_truncated=evaluation_truncated,
            omitted_record_count=total_omitted_records,
            total_matching_records=total_matching_records,
            omitted_cohort_count=agg_report.omitted_cohort_count,
            provenance_complete=provenance_complete,
            withheld_reasons=tuple(withheld_reasons),
            window_start=window_start,
            window_end=window_end,
        )

    def evaluate_from_db(
        self,
        db: Session,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        include_tool_executions: bool = False,
        limit: int = 5000,
        baseline_overrides: dict[CohortKey, str] | None = None,
    ) -> GovernanceHandoffArtifact:
        """Collect durable evidence from PICO's DB and produce a non-mutating handoff artifact."""
        rd_window = collect_from_routing_decisions_window(
            db, since=since, until=until, limit=limit
        )
        records: list[ExecutionEvidence] = list(rd_window.records)
        collection_truncated = rd_window.truncated
        omitted_count = rd_window.omitted_count
        total_matching = rd_window.total_matching_count

        if include_tool_executions:
            tx_window = collect_from_tool_executions_window(
                db, since=since, until=until, limit=limit
            )
            records.extend(tx_window.records)
            if tx_window.truncated:
                collection_truncated = True
                if omitted_count is not None and tx_window.omitted_count is not None:
                    omitted_count += tx_window.omitted_count
            if total_matching is not None and tx_window.total_matching_count is not None:
                total_matching += tx_window.total_matching_count

        return self.evaluate_evidence(
            records,
            baseline_overrides=baseline_overrides,
            window_start=since,
            window_end=until,
            collection_truncated=collection_truncated,
            omitted_record_count=omitted_count,
            total_matching_records=total_matching,
        )

    @staticmethod
    def _select_baseline(
        cohort: CohortKey,
        route_stats: list[RouteCohortStats],
        overrides: dict[CohortKey, str] | None,
    ) -> tuple[RouteCohortStats | None, str | None]:
        """Select a baseline only from explicit, validated caller policy input.

        Never substitutes the highest-volume route as a proxy for the active
        policy baseline.
        """
        if not overrides or cohort not in overrides:
            return (
                None,
                f"Withholding comparison for cohort {cohort.label()}: no explicit "
                "validated baseline route supplied.",
            )
        target_label = overrides[cohort]
        if not isinstance(target_label, str) or not target_label.strip():
            return (
                None,
                f"Invalid empty baseline override for cohort {cohort.label()}.",
            )
        for st in route_stats:
            if st.route.label() == target_label:
                return (st, None)
        return (
            None,
            f"Explicit baseline override {target_label!r} does not match any eligible "
            f"route in cohort {cohort.label()}; refusing silent fallback.",
        )

    @staticmethod
    def summarize_ephemeral_observations(collector: TraceCollector) -> dict[str, Any]:
        """Read-only diagnostic summary of in-memory TraceCollector snapshots.

        Explicitly marked ``authoritative=False``; never used as training evidence.
        """
        traces = collector.list_traces(limit=256)
        outcome_counts: dict[str, int] = {}
        for tr in traces:
            key = tr.outcome.value
            outcome_counts[key] = outcome_counts.get(key, 0) + 1
        return {
            "authoritative": False,
            "retained_traces": len(traces),
            "outcome_counts": outcome_counts,
            "rejected_conflicts_count": collector.rejected_conflicts_count,
        }
