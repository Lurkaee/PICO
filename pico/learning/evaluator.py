"""Conservative, bounded statistical aggregation and route comparison for OJ-PICO-03."""

from __future__ import annotations

import math
import statistics
from typing import Iterable

from pico.learning.models import (
    CohortKey,
    ComparisonOutcome,
    EvidenceValidationResult,
    RouteCohortStats,
    RouteComparison,
    RouteKey,
)


def wilson_score_interval(
    successes: int,
    total: int,
    z: float = 1.96,
) -> tuple[float, float]:
    """Compute the Wilson score confidence interval for a binomial proportion.

    Chosen over a normal approximation because it remains well-behaved for
    moderate sample sizes and boundary proportions (0.0 or 1.0) without
    external statistical dependencies.
    """
    if total <= 0:
        return (0.0, 0.0)
    p = max(0.0, min(1.0, successes / total))
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    half_width = (
        z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)
    ) / denom
    return (max(0.0, center - half_width), min(1.0, center + half_width))


def _percentile_95(sorted_values: list[float]) -> float | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    idx = 0.95 * (len(sorted_values) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return sorted_values[lo]
    frac = idx - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


class RouteEvaluator:
    """Deterministic, cohort-isolated evaluator for routing alternatives."""

    def __init__(
        self,
        *,
        min_samples_per_route: int = 10,
        min_success_rate_delta: float = 0.05,
        drift_threshold: float = 0.20,
        max_cohorts: int = 128,
        max_evidence_ids_per_route: int = 500,
    ) -> None:
        if min_samples_per_route < 2:
            raise ValueError("min_samples_per_route must be >= 2")
        if not (0.0 <= min_success_rate_delta <= 1.0):
            raise ValueError("min_success_rate_delta must be in [0, 1]")
        if not (0.0 < drift_threshold <= 1.0):
            raise ValueError("drift_threshold must be in (0, 1]")
        self._min_samples = min_samples_per_route
        self._min_delta = min_success_rate_delta
        self._drift_threshold = drift_threshold
        self._max_cohorts = max_cohorts
        self._max_evidence_ids = max_evidence_ids_per_route

    def aggregate(
        self,
        validated_records: Iterable[EvidenceValidationResult],
    ) -> dict[CohortKey, list[RouteCohortStats]]:
        """Aggregate eligible evidence deterministically grouped by CohortKey and RouteKey."""
        buckets: dict[CohortKey, dict[RouteKey, list[EvidenceValidationResult]]] = {}

        for item in validated_records:
            if not item.is_eligible:
                continue
            ev = item.evidence
            cohort = CohortKey(
                task_category=ev.task_category,
                data_classification=ev.data_classification,
                policy_version=ev.policy_version,
            )
            route = RouteKey(
                selected_profile=ev.selected_profile,
                provider=ev.provider,
                model_name=ev.model_name,
            )
            if cohort not in buckets:
                if len(buckets) >= self._max_cohorts:
                    continue
                buckets[cohort] = {}
            buckets[cohort].setdefault(route, []).append(item)

        aggregated: dict[CohortKey, list[RouteCohortStats]] = {}
        for cohort in sorted(
            buckets,
            key=lambda c: (c.task_category, c.data_classification, c.policy_version),
        ):
            route_stats_list: list[RouteCohortStats] = []
            for route in sorted(
                buckets[cohort],
                key=lambda r: (r.selected_profile, r.provider, r.model_name),
            ):
                items = buckets[cohort][route]
                stats = self._compute_route_stats(cohort, route, items)
                route_stats_list.append(stats)
            aggregated[cohort] = route_stats_list
        return aggregated

    def _compute_route_stats(
        self,
        cohort: CohortKey,
        route: RouteKey,
        items: list[EvidenceValidationResult],
    ) -> RouteCohortStats:
        # Sort deterministically by occurred_at (if present) then evidence_id
        ordered = sorted(
            items,
            key=lambda r: (
                r.evidence.occurred_at.timestamp() if r.evidence.occurred_at else 0.0,
                r.evidence.evidence_id,
            ),
        )
        total = len(ordered)
        successes = sum(1 for r in ordered if r.positive_eligible)
        timeouts = sum(
            1
            for r in ordered
            if r.negative_eligible and r.evidence.outcome == "timed_out"
        )
        failures = sum(
            1
            for r in ordered
            if r.negative_eligible and r.evidence.outcome != "timed_out"
        )
        sr = successes / total if total else 0.0
        ci_low, ci_high = wilson_score_interval(successes, total)

        latencies = sorted(
            r.evidence.latency_ms
            for r in ordered
            if r.evidence.latency_ms is not None
        )
        mean_lat = statistics.fmean(latencies) if latencies else None
        median_lat = statistics.median(latencies) if latencies else None
        p95_lat = _percentile_95(latencies)

        drift_detected = False
        drift_delta: float | None = None
        if total >= max(10, self._min_samples):
            mid = total // 2
            first_half = ordered[:mid]
            second_half = ordered[mid:]
            sr_first = sum(1 for r in first_half if r.positive_eligible) / len(first_half)
            sr_second = sum(1 for r in second_half if r.positive_eligible) / len(second_half)
            drift_delta = sr_second - sr_first
            if abs(drift_delta) >= self._drift_threshold:
                drift_detected = True

        evidence_ids = tuple(
            r.evidence.evidence_id for r in ordered[: self._max_evidence_ids]
        )
        return RouteCohortStats(
            cohort=cohort,
            route=route,
            sample_count=total,
            success_count=successes,
            failure_count=failures,
            timeout_count=timeouts,
            success_rate=sr,
            wilson_ci_low=ci_low,
            wilson_ci_high=ci_high,
            mean_latency_ms=mean_lat,
            median_latency_ms=median_lat,
            p95_latency_ms=p95_lat,
            drift_detected=drift_detected,
            drift_delta=drift_delta,
            evidence_ids=evidence_ids,
        )

    def compare_routes(
        self,
        baseline: RouteCohortStats,
        candidate: RouteCohortStats,
    ) -> RouteComparison:
        """Conservatively compare a candidate route against a baseline in the same cohort."""
        if baseline.cohort != candidate.cohort:
            return RouteComparison(
                cohort=baseline.cohort,
                baseline=baseline,
                candidate=candidate,
                outcome=ComparisonOutcome.INCOMPATIBLE_COHORT,
                success_rate_delta=0.0,
                ci_separated=False,
                rationale=(
                    "Cannot compare routes across incompatible cohorts "
                    f"({baseline.cohort} vs {candidate.cohort})."
                ),
            )

        delta = candidate.success_rate - baseline.success_rate
        ci_separated = candidate.wilson_ci_low > baseline.wilson_ci_high
        notes: list[str] = []

        if (
            baseline.sample_count < self._min_samples
            or candidate.sample_count < self._min_samples
        ):
            notes.append(
                f"Minimum sample requirement is {self._min_samples} per route "
                f"(baseline={baseline.sample_count}, candidate={candidate.sample_count})."
            )
            return RouteComparison(
                cohort=baseline.cohort,
                baseline=baseline,
                candidate=candidate,
                outcome=ComparisonOutcome.INSUFFICIENT_EVIDENCE,
                success_rate_delta=delta,
                ci_separated=False,
                rationale="Insufficient eligible samples to evaluate routing change.",
                uncertainty_notes=tuple(notes),
            )

        if candidate.success_count == 0:
            notes.append("Candidate route has zero positive executions.")
            return RouteComparison(
                cohort=baseline.cohort,
                baseline=baseline,
                candidate=candidate,
                outcome=ComparisonOutcome.NEGATIVE_SIGNAL_ONLY,
                success_rate_delta=delta,
                ci_separated=ci_separated,
                rationale="Candidate route has only negative/failure evidence.",
                uncertainty_notes=tuple(notes),
            )

        if baseline.drift_detected or candidate.drift_detected:
            notes.append(
                "Temporal drift detected within evidence window; withholding recommendation."
            )
            return RouteComparison(
                cohort=baseline.cohort,
                baseline=baseline,
                candidate=candidate,
                outcome=ComparisonOutcome.INCONCLUSIVE_OVERLAP,
                success_rate_delta=delta,
                ci_separated=ci_separated,
                rationale="Comparison inconclusive due to non-stationary evidence drift.",
                uncertainty_notes=tuple(notes),
            )

        if delta < self._min_delta:
            notes.append(
                f"Success rate delta ({delta:+.3f}) is below minimum threshold ({self._min_delta:.3f})."
            )
            return RouteComparison(
                cohort=baseline.cohort,
                baseline=baseline,
                candidate=candidate,
                outcome=ComparisonOutcome.NO_IMPROVEMENT,
                success_rate_delta=delta,
                ci_separated=ci_separated,
                rationale="Candidate does not meet minimum success-rate improvement threshold.",
                uncertainty_notes=tuple(notes),
            )

        if not ci_separated:
            notes.append(
                "95% Wilson confidence intervals overlap "
                f"(baseline=[{baseline.wilson_ci_low:.3f}, {baseline.wilson_ci_high:.3f}], "
                f"candidate=[{candidate.wilson_ci_low:.3f}, {candidate.wilson_ci_high:.3f}])."
            )
            return RouteComparison(
                cohort=baseline.cohort,
                baseline=baseline,
                candidate=candidate,
                outcome=ComparisonOutcome.INCONCLUSIVE_OVERLAP,
                success_rate_delta=delta,
                ci_separated=False,
                rationale="Observed improvement is within statistical uncertainty.",
                uncertainty_notes=tuple(notes),
            )

        notes.append(
            "Non-overlapping 95% Wilson confidence intervals "
            f"(baseline=[{baseline.wilson_ci_low:.3f}, {baseline.wilson_ci_high:.3f}], "
            f"candidate=[{candidate.wilson_ci_low:.3f}, {candidate.wilson_ci_high:.3f}])."
        )
        return RouteComparison(
            cohort=baseline.cohort,
            baseline=baseline,
            candidate=candidate,
            outcome=ComparisonOutcome.RECOMMENDED,
            success_rate_delta=delta,
            ci_separated=True,
            rationale=(
                f"Candidate {candidate.route.label()} outperformed baseline "
                f"{baseline.route.label()} by {delta:+.1%} with separated 95% Wilson CIs."
            ),
            uncertainty_notes=tuple(notes),
        )
