"""OJ-PICO-03: Governed, trace-driven routing-policy learning and recommendation subsystem.

This package provides offline, local-first, privacy-preserving evidence
collection, eligibility validation, conservative statistical evaluation, and
non-activating governance handoff artifacts. It never mutates active routing
policy or triggers tool execution.
"""

from pico.learning.evaluator import RouteEvaluator, wilson_score_interval
from pico.learning.evidence import (
    EvidenceValidator,
    collect_from_routing_decisions,
    collect_from_tool_executions,
)
from pico.learning.models import (
    CohortKey,
    ComparisonOutcome,
    EligibilityStatus,
    EvidenceSourceType,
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
    "CohortKey",
    "ComparisonOutcome",
    "EligibilityStatus",
    "EvidenceSourceType",
    "EvidenceValidationResult",
    "EvidenceValidator",
    "ExecutionEvidence",
    "GovernanceHandoffArtifact",
    "ProposalStatus",
    "RouteCohortStats",
    "RouteComparison",
    "RouteEvaluator",
    "RouteKey",
    "RoutingPolicyAdvisor",
    "RoutingPolicyRecommendation",
    "collect_from_routing_decisions",
    "collect_from_tool_executions",
    "wilson_score_interval",
]
