"""Data models and immutable artifacts for OJ-PICO-03 trace-driven routing learning."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class EvidenceSourceType(str, Enum):
    """Origin of an execution or routing observation."""

    ROUTING_DECISION = "routing_decision"
    TOOL_EXECUTION = "tool_execution"
    EVENT_LEDGER = "event_ledger"
    EPHEMERAL_TRACE = "ephemeral_trace"


class EligibilityStatus(str, Enum):
    """Explicit validation outcome for a candidate learning record."""

    ELIGIBLE = "eligible"
    INELIGIBLE_CLASSIFICATION = "ineligible_classification"
    INELIGIBLE_OUTCOME = "ineligible_outcome"
    INELIGIBLE_UNVERIFIED = "ineligible_unverified"
    INELIGIBLE_SYNTHETIC = "ineligible_synthetic"
    INELIGIBLE_DUPLICATE = "ineligible_duplicate"
    INELIGIBLE_PROVENANCE = "ineligible_provenance"
    INELIGIBLE_STALE_POLICY = "ineligible_stale_policy"
    INELIGIBLE_INCOMPLETE = "ineligible_incomplete"
    INELIGIBLE_NON_AUTHORITATIVE = "ineligible_non_authoritative"


class ComparisonOutcome(str, Enum):
    """Conservative outcome of comparing a candidate route against a baseline."""

    RECOMMENDED = "recommended"
    NO_IMPROVEMENT = "no_improvement"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    INCONCLUSIVE_OVERLAP = "inconclusive_overlap"
    INCOMPATIBLE_COHORT = "incompatible_cohort"
    NEGATIVE_SIGNAL_ONLY = "negative_signal_only"


class ProposalStatus(str, Enum):
    """Governance lifecycle state for routing-policy recommendations.

    Recommendations produced by OJ-PICO-03 always enter as
    ``PROPOSED_PENDING_REVIEW`` and can never self-activate.
    """

    PROPOSED_PENDING_REVIEW = "proposed_pending_review"


@dataclass(frozen=True, slots=True)
class RouteKey:
    """Normalized routing target identity."""

    selected_profile: str
    provider: str
    model_name: str

    def label(self) -> str:
        return f"{self.selected_profile}:{self.provider}/{self.model_name}"


@dataclass(frozen=True, slots=True)
class CohortKey:
    """Compatibility cohort for apples-to-apples routing comparison."""

    task_category: str
    data_classification: str
    policy_version: str


@dataclass(frozen=True, slots=True)
class ExecutionEvidence:
    """Normalized, privacy-sanitized, provenance-tracked learning evidence record.

    Contains only structural/numeric fields—never raw prompts, responses,
    documents, credentials, or raw exception messages.
    """

    evidence_id: str
    source_type: EvidenceSourceType
    authoritative: bool
    task_category: str
    data_classification: str
    selected_profile: str
    provider: str
    model_name: str
    outcome: str
    policy_version: str = "v1"
    verification_status: str | None = None
    failure_category: str | None = None
    latency_ms: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    fallback_occurred: bool = False
    synthetic: bool = False
    decision_id: str | None = None
    execution_id: str | None = None
    correlation_id: str | None = None
    trace_id: str | None = None
    occurred_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class EvidenceValidationResult:
    """Result of validating a single ExecutionEvidence record."""

    evidence: ExecutionEvidence
    status: EligibilityStatus
    reason: str
    positive_eligible: bool = False
    negative_eligible: bool = False

    @property
    def is_eligible(self) -> bool:
        return self.status == EligibilityStatus.ELIGIBLE


@dataclass(frozen=True, slots=True)
class RouteCohortStats:
    """Bounded, deterministic aggregate statistics for one route within one cohort."""

    cohort: CohortKey
    route: RouteKey
    sample_count: int
    success_count: int
    failure_count: int
    timeout_count: int
    success_rate: float
    wilson_ci_low: float
    wilson_ci_high: float
    mean_latency_ms: float | None
    median_latency_ms: float | None
    p95_latency_ms: float | None
    drift_detected: bool
    drift_delta: float | None
    evidence_ids: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class RouteComparison:
    """Conservative statistical comparison between baseline and candidate routes."""

    cohort: CohortKey
    baseline: RouteCohortStats
    candidate: RouteCohortStats
    outcome: ComparisonOutcome
    success_rate_delta: float
    ci_separated: bool
    rationale: str
    uncertainty_notes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class RoutingPolicyRecommendation:
    """Non-mutating, reviewable candidate routing-policy improvement proposal."""

    recommendation_id: str
    cohort: CohortKey
    baseline_route: RouteKey
    candidate_route: RouteKey
    comparison: RouteComparison
    rationale: str
    uncertainty_summary: str
    limitations: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    provenance_digest: str
    window_start: datetime | None
    window_end: datetime | None
    status: ProposalStatus = ProposalStatus.PROPOSED_PENDING_REVIEW
    auto_apply_permitted: bool = False


@dataclass(frozen=True, slots=True)
class GovernanceHandoffArtifact:
    """Non-mutating review artifact submitted for human governance approval."""

    artifact_id: str
    generated_at: datetime
    target_policy_authority: str
    requires_human_approval: bool
    auto_apply_permitted: bool
    recommendations: tuple[RoutingPolicyRecommendation, ...]
    rejected_comparisons: tuple[RouteComparison, ...]
    ineligible_counts: dict[str, int]
    total_records_inspected: int
    total_eligible_records: int
    drift_warnings: tuple[str, ...]
    limitations: tuple[str, ...]
