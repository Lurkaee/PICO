"""OJ-PICO-03: Governed, trace-driven routing-policy learning and recommendation subsystem.

This package provides offline, local-first, privacy-preserving evidence
collection, eligibility validation, conservative statistical evaluation, and
non-activating governance handoff artifacts. It never mutates active routing
policy or triggers tool execution.
"""

from pico.learning.evaluator import (
    AggregationReport,
    RouteEvaluator,
    wilson_score_interval,
)
from pico.learning.evidence import (
    MAX_COLLECTION_LIMIT,
    EvidenceValidator,
    collect_from_routing_decisions,
    collect_from_routing_decisions_window,
    collect_from_tool_executions,
    collect_from_tool_executions_window,
)
from pico.learning.models import (
    CohortKey,
    ComparisonOutcome,
    EligibilityStatus,
    EvidenceCollectionResult,
    EvidenceSourceType,
    EvidenceValidationBatch,
    EvidenceValidationResult,
    ExecutionEvidence,
    GovernanceHandoffArtifact,
    ProposalStatus,
    RouteCohortStats,
    RouteComparison,
    RouteKey,
    RoutingPolicyRecommendation,
)
from pico.learning.recommender import RoutingPolicyAdvisor

__all__ = [
    "AggregationReport",
    "CohortKey",
    "ComparisonOutcome",
    "EligibilityStatus",
    "EvidenceCollectionResult",
    "EvidenceSourceType",
    "EvidenceValidationBatch",
    "EvidenceValidationResult",
    "EvidenceValidator",
    "ExecutionEvidence",
    "GovernanceHandoffArtifact",
    "MAX_COLLECTION_LIMIT",
    "ProposalStatus",
    "RouteCohortStats",
    "RouteComparison",
    "RouteEvaluator",
    "RouteKey",
    "RoutingPolicyAdvisor",
    "RoutingPolicyRecommendation",
    "collect_from_routing_decisions",
    "collect_from_routing_decisions_window",
    "collect_from_tool_executions",
    "collect_from_tool_executions_window",
    "wilson_score_interval",
]
