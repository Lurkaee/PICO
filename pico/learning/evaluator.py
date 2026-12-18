"""Conservative, bounded statistical aggregation and route comparison for OJ-PICO-03."""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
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

    Assumes ``total`` represents independent Bernoulli observations. Chosen over
    a normal approximation because it remains well-behaved for moderate sample
    sizes and boundary proportions (0.0 or 1.0) without external dependencies.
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


@dataclass(frozen=True, slots=True)
class _IndependentObservation:
    """One conservatively aggregated request-level observation unit.

    Multiple routing-decision steps sharing the same ``(conversation_id,
    message_id)`` are collapsed into a single independent unit so correlated
    multi-step requests cannot inflate effective sample size.
    """

    unit_key: tuple[str, str]
    occurred_ts: float
    outcome_kind: str  # "success" | "timeout" | "failure"
    latency_ms: float | None
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AggregationReport:
    """Bounded aggregation result including explicit cohort truncation metadata."""

    cohorts: dict[CohortKey, list[RouteCohortStats]]
    omitted_cohort_count: int
    truncated: bool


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
        if max_cohorts < 1:
            raise ValueError("max_cohorts must be >= 1")
        if max_evidence_ids_per_route < 1:
            raise ValueError("max_evidence_ids_per_route must be >= 1")
        self._min_samples = min_samples_per_route
        self._min_delta = min_success_rate_delta
        self._drift_threshold = drift_threshold
        self._max_cohorts = max_cohorts
        self._max_evidence_ids = max_evidence_ids_per_route

    @property
    def max_cohorts(self) -> int:
        return self._max_cohorts

    @property
    def max_evidence_ids_per_route(self) -> int:
        return self._max_evidence_ids

    def aggregate_with_report(
        self,
        validated_records: Iterable[EvidenceValidationResult],
    ) -> AggregationReport:
        """Aggregate eligible evidence and report whether cohorts were omitted."""
        buckets: dict[CohortKey, dict[RouteKey, list[EvidenceValidationResult]]] = {}
        omitted_cohorts: set[CohortKey] = set()

        for item in validated_records:
            if not item.is_eligible:
                continue
            ev = item.evidence
            if (
                ev.task_category is None
                or ev.policy_version is None
                or ev.decision_rule is None
                or ev.cloud_approved is None
                or ev.fallback_occurred is None
                or ev.selected_profile is None
                or ev.provider is None
                or ev.model_name is None
            ):
                continue

            cohort = CohortKey(
                task_category=ev.task_category,
                data_classification=ev.data_classification,
                policy_version=ev.policy_version,
                decision_rule=ev.decision_rule,
                cloud_approved=ev.cloud_approved,
                fallback_occurred=ev.fallback_occurred,
                requested_profile=ev.requested_profile,
            )
            route = RouteKey(
                selected_profile=ev.selected_profile,
                provider=ev.provider,
                model_name=ev.model_name,
            )
            if cohort not in buckets:
                if len(buckets) >= self._max_cohorts:
                    omitted_cohorts.add(cohort)
                    continue
                buckets[cohort] = {}
            buckets[cohort].setdefault(route, []).append(item)

        aggregated: dict[CohortKey, list[RouteCohortStats]] = {}
        for cohort in sorted(buckets, key=lambda c: c.sort_key()):
            route_stats_list: list[RouteCohortStats] = []
            for route in sorted(
                buckets[cohort],
                key=lambda r: (r.selected_profile, r.provider, r.model_name),
            ):
                items = buckets[cohort][route]
                stats = self._compute_route_stats(cohort, route, items)
                route_stats_list.append(stats)
            aggregated[cohort] = route_stats_list

        return AggregationReport(
            cohorts=aggregated,
            omitted_cohort_count=len(omitted_cohorts),
            truncated=bool(omitted_cohorts),
        )

    def aggregate(
        self,
        validated_records: Iterable[EvidenceValidationResult],
    ) -> dict[CohortKey, list[RouteCohortStats]]:
        """Aggregate eligible evidence deterministically grouped by CohortKey and RouteKey."""
        return self.aggregate_with_report(validated_records).cohorts

    @staticmethod
    def _cluster_observations(
        items: list[EvidenceValidationResult],
    ) -> list[_IndependentObservation]:
        """Collapse correlated multi-step rows per ``(conversation_id, message_id)``.

        Outcome precedence within a single request cluster is conservative and
        deterministic: ``failure`` > ``timeout`` > ``success``.
        """
        clusters: dict[tuple[str, str], list[EvidenceValidationResult]] = {}
        for item in items:
            ev = item.evidence
            if ev.conversation_id and ev.message_id:
                key = (ev.conversation_id, ev.message_id)
            else:
                # Only reachable if validator ran with require_independence_provenance=False.
                key = ("__unclustered__", ev.evidence_id)
            clusters.setdefault(key, []).append(item)

        observations: list[_IndependentObservation] = []
        for unit_key, members in clusters.items():
            has_failure = any(
                m.negative_eligible and m.evidence.outcome != "timed_out"
                for m in members
            )
            has_timeout = any(
                m.negative_eligible and m.evidence.outcome == "timed_out"
                for m in members
            )
            if has_failure:
                outcome_kind = "failure"
            elif has_timeout:
                outcome_kind = "timeout"
            else:
                outcome_kind = "success"

            timestamps = [
                m.evidence.occurred_at.timestamp()
                for m in members
                if m.evidence.occurred_at is not None
            ]
            occurred_ts = min(timestamps) if timestamps else 0.0

            latencies = [
                m.evidence.latency_ms
                for m in members
                if m.evidence.latency_ms is not None
            ]
            mean_lat = statistics.fmean(latencies) if latencies else None
            ev_ids = tuple(sorted({m.evidence.evidence_id for m in members}))

            observations.append(
                _IndependentObservation(
                    unit_key=unit_key,
                    occurred_ts=occurred_ts,
                    outcome_kind=outcome_kind,
                    latency_ms=mean_lat,
                    evidence_ids=ev_ids,
                )
            )

        observations.sort(key=lambda o: (o.occurred_ts, o.unit_key[0], o.unit_key[1]))
        return observations

    def _compute_route_stats(
        self,
        cohort: CohortKey,
        route: RouteKey,
        items: list[EvidenceValidationResult],
    ) -> RouteCohortStats:
        observations = self._cluster_observations(items)
        total = len(observations)
        raw_record_count = len(items)

        successes = sum(1 for o in observations if o.outcome_kind == "success")
        timeouts = sum(1 for o in observations if o.outcome_kind == "timeout")
        failures = sum(1 for o in observations if o.outcome_kind == "failure")

        sr = successes / total if total else 0.0
        ci_low, ci_high = wilson_score_interval(successes, total)

        latencies = sorted(
            o.latency_ms for o in observations if o.latency_ms is not None
        )
        mean_lat = statistics.fmean(latencies) if latencies else None
        median_lat = statistics.median(latencies) if latencies else None
        p95_lat = _percentile_95(latencies)

        drift_detected = False
        drift_delta: float | None = None
        if total >= max(10, self._min_samples):
            mid = total // 2
            first_half = observations[:mid]
            second_half = observations[mid:]
            sr_first = sum(1 for o in first_half if o.outcome_kind == "success") / len(
                first_half
            )
            sr_second = sum(
                1 for o in second_half if o.outcome_kind == "success"
            ) / len(second_half)
            drift_delta = sr_second - sr_first
            if abs(drift_delta) >= self._drift_threshold:
                drift_detected = True

        all_evidence_ids = sorted(
            {eid for o in observations for eid in o.evidence_ids}
        )
        retained_ids = tuple(all_evidence_ids[: self._max_evidence_ids])
        omitted_evidence_count = max(0, len(all_evidence_ids) - len(retained_ids))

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
            evidence_ids=retained_ids,
            raw_record_count=raw_record_count,
            provenance_complete=(omitted_evidence_count == 0),
            omitted_evidence_count=omitted_evidence_count,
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
                    f"({baseline.cohort.label()} vs {candidate.cohort.label()})."
                ),
            )

        delta = candidate.success_rate - baseline.success_rate
        ci_separated = candidate.wilson_ci_low > baseline.wilson_ci_high
        notes: list[str] = []

        if not baseline.provenance_complete or not candidate.provenance_complete:
            notes.append(
                "Incomplete evidence provenance: evidence_ids were capped below total "
                f"underlying records (baseline_omitted={baseline.omitted_evidence_count}, "
                f"candidate_omitted={candidate.omitted_evidence_count})."
            )
            return RouteComparison(
                cohort=baseline.cohort,
                baseline=baseline,
                candidate=candidate,
                outcome=ComparisonOutcome.INCOMPLETE_PROVENANCE,
                success_rate_delta=delta,
                ci_separated=ci_separated,
                rationale="Withholding comparison because evidence provenance is incomplete.",
                uncertainty_notes=tuple(notes),
            )

        if (
            baseline.sample_count < self._min_samples
            or candidate.sample_count < self._min_samples
        ):
            notes.append(
                f"Minimum independent observation requirement is {self._min_samples} per route "
                f"(baseline={baseline.sample_count}, candidate={candidate.sample_count})."
            )
            return RouteComparison(
                cohort=baseline.cohort,
                baseline=baseline,
                candidate=candidate,
                outcome=ComparisonOutcome.INSUFFICIENT_EVIDENCE,
                success_rate_delta=delta,
                ci_separated=False,
                rationale="Insufficient independent eligible observations to evaluate routing change.",
                uncertainty_notes=tuple(notes),
            )

        if candidate.success_count == 0:
            notes.append("Candidate route has zero positive independent observations.")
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
                f"{baseline.route.label()} by {delta:+.1%} with separated 95% Wilson CIs "
                f"(independent n={baseline.sample_count} vs {candidate.sample_count})."
            ),
            uncertainty_notes=tuple(notes),
        )
