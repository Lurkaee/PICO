from typing import Any

from pydantic import BaseModel, Field

from pico.core.classification import (
    CLASSIFICATION_SEVERITY,
    VALID_CLASSIFICATIONS,
)
from pico.core.classification import (
    compute_effective_classification as _compute_effective_classification,
)
from pico.core.classification import (
    normalize_classification as _normalize_classification,
)
from pico.core.config import settings
from pico.core.content_scanner import get_content_scanner
from pico.core.errors import ValidationError
from pico.core.id_gen import generate_id


# Explicit, source-controlled routing-policy version identifier.
#
# Version-bump semantics:
# - MAJOR: Changes to classification/privacy invariants, rule precedence, or
#   cloud-eligibility boundaries.
# - MINOR: Additions or modifications to routing rules, task-category mappings,
#   or fallback selection logic that can alter route choice for identical inputs.
# - PATCH: Non-behavioral metadata schema changes or documentation updates.
ROUTING_POLICY_VERSION = "routing-policy/1.0.0"


class StepRoutingDecision(BaseModel):
    decision_id: str
    selected_profile: str
    provider: str
    model_name: str
    decision_rule: str
    reason: str
    data_classification: str
    task_category: str
    cloud_approved: bool
    fallback_profiles: list[str] = Field(default_factory=list)
    estimated_cost_cents: float = 0.0
    policy_version: str = ROUTING_POLICY_VERSION
    requested_profile: str | None = None


def build_routing_metadata(
    decision: StepRoutingDecision,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build allowlisted structural routing metadata for persistence.

    Never persists raw prompts, user content, credentials, or private context.
    """
    metadata: dict[str, Any] = {
        "policy_version": decision.policy_version,
        "requested_profile": decision.requested_profile,
        "fallback_profiles": list(decision.fallback_profiles),
    }
    if extra:
        for key, value in extra.items():
            if key in ("reason", "fallback_profiles") and key not in metadata:
                metadata[key] = value
            elif key == "reason":
                metadata[key] = value
    return metadata


class RoutingService:
    """Deterministic, policy-driven model router for PICO."""

    POLICY_VERSION = ROUTING_POLICY_VERSION
    VALID_CLASSIFICATIONS = set(VALID_CLASSIFICATIONS)
    CLASSIFICATION_SEVERITY: dict[str, int] = dict(CLASSIFICATION_SEVERITY)
    REASONING_CATEGORIES = {"planning", "coding", "verification"}
    ROUTINE_CATEGORIES = {"intent_classification", "entity_extraction", "summarization", "general_chat"}

    def __init__(self) -> None:
        pass

    def normalize_classification(self, classification: str | None) -> str:
        """Enforce invariant: missing or ambiguous classification defaults to private (INTERNAL)."""
        return _normalize_classification(classification)

    def compute_effective_classification(
        self, classifications: list[str | None] | tuple[str | None, ...] | set[str | None]
    ) -> str:
        """Compute deterministic effective sensitivity across all items in context.

        Invariants:
        - Any unknown, missing, or invalid classification defaults to private ('INTERNAL').
        - Highest sensitivity among items dominates ('SECRET' > 'SENSITIVE' > 'INTERNAL' > 'PUBLIC').
        - Mixed-classification context defaults to the highest severity level and remains local.
        - Returns 'INTERNAL' if empty.
        """
        return _compute_effective_classification(classifications)

    def resolve_route(
        self,
        task_category: str = "general_chat",
        data_classification: str | None = None,
        context_classifications: list[str | None] | tuple[str | None, ...] | None = None,
        requested_profile: str | None = None,
        cloud_approved: bool = False,
        contents: list[str] | None = None,
    ) -> StepRoutingDecision:
        """Resolve model route based strictly on deterministic policy invariants."""
        decision_id = generate_id("route")

        items_to_evaluate: list[str | None] = []
        if context_classifications:
            items_to_evaluate.extend(context_classifications)
        if data_classification is not None:
            items_to_evaluate.append(data_classification)
        if contents:
            scanner = get_content_scanner()
            for text in contents:
                scan_res = scanner.scan(text, existing_classification=data_classification)
                items_to_evaluate.append(scan_res.effective_classification)

        if items_to_evaluate:
            classification = self.compute_effective_classification(items_to_evaluate)
        else:
            classification = self.normalize_classification(data_classification)

        category = task_category.strip().lower() if task_category else "general_chat"

        # Determine local profile and provider
        if settings.DEFAULT_PROVIDER == "mock":
            local_profile = "mock"
            local_provider = "mock"
            local_model = "pico-mock-deterministic"
        else:
            local_profile = "local-small"
            local_provider = "ollama"
            local_model = settings.OLLAMA_MODEL

        # Rule 1: SECRET Data Invariant -> Hard Local Pin
        if classification == "SECRET":
            if requested_profile in ("cloud-strong", "cloud"):
                raise ValidationError(
                    "Data classified as SECRET is strictly prohibited from cloud transmission."
                )
            return StepRoutingDecision(
                decision_id=decision_id,
                selected_profile=local_profile,
                provider=local_provider,
                model_name=local_model,
                decision_rule="RULE_SECRET_LOCAL_PIN",
                reason="SECRET data classification: strictly pinned to local execution.",
                data_classification=classification,
                task_category=category,
                cloud_approved=False,
                fallback_profiles=[],
                estimated_cost_cents=0.0,
                policy_version=self.POLICY_VERSION,
                requested_profile=requested_profile,
            )

        # Rule 2: Ineligible Private Data (INTERNAL / SENSITIVE) -> Local Pin
        # (In Phase 1 Slice 2, cloud eligibility is strictly restricted to PUBLIC data)
        if classification in ("INTERNAL", "SENSITIVE"):
            if requested_profile in ("cloud-strong", "cloud"):
                raise ValidationError(
                    f"Data classification '{classification}' is not eligible for cloud processing in this policy slice."
                )
            return StepRoutingDecision(
                decision_id=decision_id,
                selected_profile=local_profile,
                provider=local_provider,
                model_name=local_model,
                decision_rule="RULE_PRIVATE_LOCAL_PIN",
                reason=f"Data classification '{classification}' is private and pinned to local execution.",
                data_classification=classification,
                task_category=category,
                cloud_approved=False,
                fallback_profiles=[],
                estimated_cost_cents=0.0,
                policy_version=self.POLICY_VERSION,
                requested_profile=requested_profile,
            )

        # Rule 3: PUBLIC Data -> Evaluate Cloud Routing Eligibility
        # Request is eligible for cloud IF cloud is enabled AND (requested or complex reasoning)
        is_reasoning_task = category in self.REASONING_CATEGORIES
        wants_cloud = requested_profile in ("cloud-strong", "cloud") or is_reasoning_task

        if wants_cloud and settings.CLOUD_ENABLED:
            cloud_model = settings.CLOUD_MODEL or "gpt-4o-mini"
            return StepRoutingDecision(
                decision_id=decision_id,
                selected_profile="cloud-strong",
                provider="cloud",
                model_name=cloud_model,
                decision_rule="RULE_CLOUD_ELIGIBLE_APPROVED",
                reason="PUBLIC data classification and cloud access explicitly enabled.",
                data_classification=classification,
                task_category=category,
                cloud_approved=True,
                fallback_profiles=[local_profile],
                estimated_cost_cents=0.05,
                policy_version=self.POLICY_VERSION,
                requested_profile=requested_profile,
            )

        # Rule 4: PUBLIC Data with Cloud Disabled or Routine Task -> Route to Local
        decision_rule = (
            "RULE_CLOUD_DISABLED_FALLBACK"
            if wants_cloud
            else "RULE_ROUTINE_LOCAL"
        )
        reason = (
            "Cloud access is disabled by policy; routed to local execution."
            if wants_cloud
            else "Routine task with public classification: routed to local execution."
        )

        return StepRoutingDecision(
            decision_id=decision_id,
            selected_profile=local_profile,
            provider=local_provider,
            model_name=local_model,
            decision_rule=decision_rule,
            reason=reason,
            data_classification=classification,
            task_category=category,
            cloud_approved=False,
            fallback_profiles=[],
            estimated_cost_cents=0.0,
            policy_version=self.POLICY_VERSION,
            requested_profile=requested_profile,
        )
