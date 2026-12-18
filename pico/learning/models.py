"""Data models and immutable artifacts for OJ-PICO-03 trace-driven routing learning."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from types import MappingProxyType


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
    INELIGIBLE_MISSING_POLICY_VERSION = "ineligible_missing_policy_version"
    INELIGIBLE_STALE_POLICY = "ineligible_stale_policy"
    INELIGIBLE_INCOMPLETE = "ineligible_incomplete"
    INELIGIBLE_NON_AUTHORITATIVE = "ineligible_non_authoritative"
    INELIGIBLE_UNCORRELATED_CAPABILITY = "ineligible_uncorrelated_capability"


class ComparisonOutcome(str, Enum):
    """Conservative outcome of comparing a candidate route against a baseline."""

    RECOMMENDED = "recommended"
    NO_IMPROVEMENT = "no_improvement"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    INCONCLUSIVE_OVERLAP = "inconclusive_overlap"
    INCONCLUSIVE_BASELINE = "inconclusive_baseline"
    INCOMPATIBLE_COHORT = "incompatible_cohort"
    INCOMPLETE_PROVENANCE = "incomplete_provenance"
    TRUNCATED_EVALUATION = "truncated_evaluation"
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
    """Strict compatibility cohort for apples-to-apples routing comparison.

    Observations selected under materially different routing conditions (rule,
    cloud approval, fallback state, policy version, or requested profile) are
    never placed into the same cohort.
    """

    task_category: str
    data_classification: str
    policy_version: str
    decision_rule: str
    cloud_approved: bool
    fallback_occurred: bool
    requested_profile: str | None = None

    def sort_key(self) -> tuple[str, str, str, str, bool, bool, str]:
        return (
            self.task_category,
            self.data_classification,
            self.policy_version,
            self.decision_rule,
            self.cloud_approved,
            self.fallback_occurred,
            self.requested_profile if self.requested_profile is not None else "",
        )

    def label(self) -> str:
        req = self.requested_profile if self.requested_profile is not None else "none"
        return (
            f"({self.task_category}, {self.data_classification}, {self.policy_version}, "
            f"rule={self.decision_rule}, cloud_approved={self.cloud_approved}, "
            f"fallback={self.fallback_occurred}, requested_profile={req})"
        )


@dataclass(frozen=True, slots=True)
class ExecutionEvidence:
    """Normalized, privacy-sanitized, provenance-tracked learning evidence record.

    Contains only structural/numeric fields—never raw prompts, responses,
    documents, credentials, or raw exception messages.
    """

    evidence_id: str
    source_type: EvidenceSourceType
    authoritative: bool
    task_category: str | None
    data_classification: str
    selected_profile: str | None
    provider: str | None
    model_name: str | None
    outcome: str
    policy_version: str | None = None
    decision_rule: str | None = None
    cloud_approved: bool | None = None
    fallback_occurred: bool | None = None
    requested_profile: str | None = None
    requested_profile_known: bool = False
    verification_status: str | None = None
    failure_category: str | None = None
    latency_ms: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    synthetic: bool = False
    decision_id: str | None = None
    execution_id: str | None = None
    correlation_id: str | None = None
    conversation_id: str | None = None
    message_id: str | None = None
    step_index: int | None = None
    trace_id: str | None = None
    occurred_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class EvidenceCollectionResult:
    """Bounded durable evidence collection result with explicit truncation metadata."""

    records: tuple[ExecutionEvidence, ...]
    inspected_count: int
    total_matching_count: int | None
    limit: int
    truncated: bool
    omitted_count: int | None
    window_start: datetime | None
    window_end: datetime | None
    source_type: EvidenceSourceType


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
class EvidenceValidationBatch:
    """Bounded validation batch output with explicit truncation reporting."""

    results: tuple[EvidenceValidationResult, ...]
    inspected_count: int
    limit: int
    truncated: bool
    omitted_count: int


@dataclass(frozen=True, slots=True)
class RouteCohortStats:
    """Bounded, deterministic aggregate statistics for one route within one cohort.

    ``sample_count`` counts independent observation units (unique
    ``(conversation_id, message_id)`` clusters), while ``raw_record_count``
    reports the underlying count of durable routing-decision rows.
    """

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
    raw_record_count: int = 0
    provenance_complete: bool = True
    omitted_evidence_count: int = 0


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
    ineligible_counts: Mapping[str, int]
    total_records_inspected: int
    total_eligible_records: int
    drift_warnings: tuple[str, ...]
    limitations: tuple[str, ...]
    collection_truncated: bool = False
    evaluation_truncated: bool = False
    omitted_record_count: int | None = None
    total_matching_records: int | None = None
    omitted_cohort_count: int = 0
    provenance_complete: bool = True
    withheld_reasons: tuple[str, ...] = field(default_factory=tuple)
    window_start: datetime | None = None
    window_end: datetime | None = None

    def __post_init__(self) -> None:
        # Ensure callers cannot mutate nested mapping state on a frozen artifact.
        object.__setattr__(
            self,
            "ineligible_counts",
            MappingProxyType(dict(self.ineligible_counts)),
        )
