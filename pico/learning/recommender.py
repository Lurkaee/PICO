"""Recommendation generation and non-mutating governance handoff for OJ-PICO-03."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy.orm import Session

from pico.learning.evaluator import RouteEvaluator
from pico.learning.evidence import (
    EvidenceValidator,
    collect_from_routing_decisions,
    collect_from_tool_executions,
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
    "SENSITIVE and SECRET records are excluded by default; recommendations apply only to eligible cohorts.",
    "Proposals are non-activating and require explicit human governance approval before any RoutingService change.",
)


def _compute_provenance_digest(
    cohort: CohortKey,
    baseline: RouteCohortStats,
    candidate: RouteCohortStats,
) -> str:
    payload = "|".join(
        [
            cohort.task_category,
            cohort.data_classification,
            cohort.policy_version,
            baseline.route.label(),
            candidate.route.label(),
            ",".join(sorted(baseline.evidence_ids)),
            ",".join(sorted(candidate.evidence_ids)),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


class RoutingPolicyAdvisor:
    """Offline, non-mutating trace-driven routing-policy recommendation advisor."""

    def __init__(
        self,
        *,
        validator: EvidenceValidator | None = None,
        evaluator: RouteEvaluator | None = None,
        max_recommendations: int = 32,
    ) -> None:
        self._validator = validator or EvidenceValidator()
        self._evaluator = evaluator or RouteEvaluator()
        self._max_recommendations = max(1, max_recommendations)
        self._seen_digests: set[str] = set()

    def evaluate_evidence(
        self,
        records: Iterable[ExecutionEvidence],
        *,
        baseline_overrides: dict[CohortKey, str] | None = None,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
    ) -> GovernanceHandoffArtifact:
        """Validate, aggregate, compare, and package non-activating routing recommendations."""
        validated = self._validator.validate_batch(records)
        ineligible_counts: dict[str, int] = {}
        eligible_count = 0
        for res in validated:
            if res.is_eligible:
                eligible_count += 1
            else:
                key = res.status.value
                ineligible_counts[key] = ineligible_counts.get(key, 0) + 1

        aggregated = self._evaluator.aggregate(validated)
        recommendations: list[RoutingPolicyRecommendation] = []
        rejected_comparisons: list[RouteComparison] = []
        drift_warnings: list[str] = []

        for cohort, route_stats in aggregated.items():
            for st in route_stats:
                if st.drift_detected and st.drift_delta is not None:
                    drift_warnings.append(
                        f"Drift detected in cohort ({cohort.task_category}, {cohort.data_classification}, "
                        f"{cohort.policy_version}) for {st.route.label()}: delta={st.drift_delta:+.2f}"
                    )

            if len(route_stats) < 2:
                continue

            baseline = self._select_baseline(cohort, route_stats, baseline_overrides)
            for candidate in route_stats:
                if candidate.route == baseline.route:
                    continue
                comparison = self._evaluator.compare_routes(baseline, candidate)
                if comparison.outcome != ComparisonOutcome.RECOMMENDED:
                    rejected_comparisons.append(comparison)
                    continue

                digest = _compute_provenance_digest(cohort, baseline, candidate)
                if digest in self._seen_digests:
                    continue
                if len(recommendations) >= self._max_recommendations:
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
        records = collect_from_routing_decisions(db, since=since, until=until, limit=limit)
        if include_tool_executions:
            records.extend(
                collect_from_tool_executions(db, since=since, until=until, limit=limit)
            )
        return self.evaluate_evidence(
            records,
            baseline_overrides=baseline_overrides,
            window_start=since,
            window_end=until,
        )

    @staticmethod
    def _select_baseline(
        cohort: CohortKey,
        route_stats: list[RouteCohortStats],
        overrides: dict[CohortKey, str] | None,
    ) -> RouteCohortStats:
        if overrides and cohort in overrides:
            target_label = overrides[cohort]
            for st in route_stats:
                if st.route.label() == target_label:
                    return st
        # Default deterministic baseline: highest sample count, tie-break by route label
        return max(route_stats, key=lambda s: (s.sample_count, s.route.label()))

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
