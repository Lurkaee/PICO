"""Authoritative evidence collection and strict eligibility validation for OJ-PICO-03."""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from pico.core.classification import VALID_CLASSIFICATIONS
from pico.learning.models import (
    EligibilityStatus,
    EvidenceSourceType,
    EvidenceValidationResult,
    ExecutionEvidence,
)
from pico.models.routing_decision import RoutingDecision
from pico.models.tool_execution import ToolExecution

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")

_NON_LEARNING_OUTCOMES: frozenset[str] = frozenset(
    {
        "cancelled",
        "canceled",
        "awaiting_approval",
        "approval_denied",
        "rejected",
        "pending",
        "queued",
        "running",
        "verifying",
        "retry_scheduled",
    }
)

_POSITIVE_OUTCOMES: frozenset[str] = frozenset({"success", "succeeded"})
_NEGATIVE_OUTCOMES: frozenset[str] = frozenset({"failed", "error", "timed_out"})


def _clean_token(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or not _SAFE_TOKEN_RE.match(stripped):
        return None
    return stripped


def collect_from_routing_decisions(
    db: Session,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 5000,
) -> list[ExecutionEvidence]:
    """Collect durable routing observations from PICO's RoutingDecision table."""
    bounded_limit = max(1, min(limit, 10_000))
    stmt = select(RoutingDecision).order_by(RoutingDecision.created_at.asc())
    if since is not None:
        stmt = stmt.where(RoutingDecision.created_at >= since)
    if until is not None:
        stmt = stmt.where(RoutingDecision.created_at <= until)
    stmt = stmt.limit(bounded_limit)

    rows = list(db.execute(stmt).scalars().all())
    records: list[ExecutionEvidence] = []
    for row in rows:
        meta = row.metadata_json if isinstance(row.metadata_json, dict) else {}
        policy_version = _clean_token(meta.get("policy_version")) or "v1"
        failure_category = _clean_token(meta.get("failure_category"))
        if failure_category is None and row.outcome in _NEGATIVE_OUTCOMES:
            failure_category = "provider_error" if row.outcome == "error" else row.outcome
        is_synthetic = bool(meta.get("synthetic")) or row.provider == "mock"
        records.append(
            ExecutionEvidence(
                evidence_id=f"rd:{row.id}",
                source_type=EvidenceSourceType.ROUTING_DECISION,
                authoritative=True,
                task_category=_clean_token(row.task_category) or "unknown",
                data_classification=(row.data_classification or "").strip().upper(),
                selected_profile=_clean_token(row.selected_profile) or "unknown",
                provider=_clean_token(row.provider) or "unknown",
                model_name=_clean_token(row.model_name) or "unknown",
                outcome=(row.outcome or "").strip().lower(),
                policy_version=policy_version,
                verification_status=None,
                failure_category=failure_category,
                latency_ms=row.latency_ms,
                prompt_tokens=row.prompt_tokens,
                completion_tokens=row.completion_tokens,
                fallback_occurred=bool(row.fallback_occurred),
                synthetic=is_synthetic,
                decision_id=row.id,
                execution_id=_clean_token(meta.get("execution_id")),
                correlation_id=_clean_token(meta.get("correlation_id")),
                trace_id=None,
                occurred_at=row.created_at,
            )
        )
    return records


def collect_from_tool_executions(
    db: Session,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 5000,
) -> list[ExecutionEvidence]:
    """Collect durable execution observations from PICO's ToolExecution table."""
    bounded_limit = max(1, min(limit, 10_000))
    stmt = select(ToolExecution).order_by(ToolExecution.created_at.asc())
    if since is not None:
        stmt = stmt.where(ToolExecution.created_at >= since)
    if until is not None:
        stmt = stmt.where(ToolExecution.created_at <= until)
    stmt = stmt.limit(bounded_limit)

    rows = list(db.execute(stmt).scalars().all())
    records: list[ExecutionEvidence] = []
    for row in rows:
        meta = row.metadata_json if isinstance(row.metadata_json, dict) else {}
        latency_ms: float | None = None
        if row.started_at is not None and row.completed_at is not None:
            delta_ms = (row.completed_at - row.started_at).total_seconds() * 1000.0
            if math.isfinite(delta_ms) and delta_ms >= 0.0:
                latency_ms = delta_ms
        is_synthetic = bool(meta.get("synthetic"))
        records.append(
            ExecutionEvidence(
                evidence_id=f"exec:{row.id}",
                source_type=EvidenceSourceType.TOOL_EXECUTION,
                authoritative=True,
                task_category=_clean_token(row.capability_id) or "unknown",
                data_classification=(row.data_classification or "").strip().upper(),
                selected_profile=_clean_token(meta.get("selected_profile")) or "capability",
                provider=_clean_token(meta.get("provider")) or "pico_engine",
                model_name=_clean_token(meta.get("model_name")) or row.capability_id,
                outcome=(row.status or "").strip().lower(),
                policy_version=_clean_token(meta.get("policy_version")) or "v1",
                verification_status=(row.verification_status or "").strip().lower() or None,
                failure_category=_clean_token(meta.get("failure_category")) or (
                    row.status if row.status in ("failed", "timed_out") else None
                ),
                latency_ms=latency_ms,
                prompt_tokens=None,
                completion_tokens=None,
                fallback_occurred=False,
                synthetic=is_synthetic,
                decision_id=_clean_token(meta.get("decision_id")),
                execution_id=row.id,
                correlation_id=_clean_token(meta.get("_obs_correlation_id")),
                trace_id=None,
                occurred_at=row.completed_at or row.created_at,
            )
        )
    return records


class EvidenceValidator:
    """Fail-closed eligibility validator for routing-policy learning evidence."""

    def __init__(
        self,
        *,
        allowed_classifications: frozenset[str] = frozenset({"PUBLIC", "INTERNAL"}),
        allowed_policy_versions: frozenset[str] | None = None,
        exclude_synthetic: bool = True,
        require_authoritative: bool = True,
        max_records: int = 5000,
    ) -> None:
        for cls in allowed_classifications:
            if cls not in VALID_CLASSIFICATIONS:
                raise ValueError(f"Invalid allowed classification: {cls!r}")
            if cls in ("SENSITIVE", "SECRET"):
                raise ValueError(
                    f"Classification {cls!r} cannot be permitted for learning by default."
                )
        if max_records < 1:
            raise ValueError("max_records must be >= 1")
        self._allowed_classifications = allowed_classifications
        self._allowed_policy_versions = allowed_policy_versions
        self._exclude_synthetic = exclude_synthetic
        self._require_authoritative = require_authoritative
        self._max_records = max_records

    def validate_batch(
        self,
        records: Iterable[ExecutionEvidence],
    ) -> list[EvidenceValidationResult]:
        """Validate a bounded batch of ExecutionEvidence records deterministically."""
        results: list[EvidenceValidationResult] = []
        seen_keys: set[tuple[str, str]] = set()
        seen_corr_by_id: dict[str, str] = {}

        for idx, ev in enumerate(records):
            if idx >= self._max_records:
                break
            results.append(self._validate_one(ev, seen_keys, seen_corr_by_id))
        return results

    def _validate_one(
        self,
        ev: ExecutionEvidence,
        seen_keys: set[tuple[str, str]],
        seen_corr_by_id: dict[str, str],
    ) -> EvidenceValidationResult:
        # 1. Classification gate (fail closed on missing/unknown/SENSITIVE/SECRET)
        norm_cls = (ev.data_classification or "").strip().upper()
        if norm_cls not in VALID_CLASSIFICATIONS or norm_cls not in self._allowed_classifications:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_CLASSIFICATION,
                reason=f"Classification {ev.data_classification!r} is excluded from learning.",
            )

        # 2. Authoritative source gate (ephemeral TraceCollector snapshots cannot train policy)
        if self._require_authoritative and (
            not ev.authoritative or ev.source_type == EvidenceSourceType.EPHEMERAL_TRACE
        ):
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_NON_AUTHORITATIVE,
                reason="Ephemeral or non-authoritative observations cannot be used as training evidence.",
            )

        # 3. Provenance completeness and contradiction checks
        durable_id = ev.decision_id or ev.execution_id
        if not ev.evidence_id or not durable_id:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_PROVENANCE,
                reason="Missing stable durable provenance identifier (decision_id or execution_id).",
            )
        if ev.correlation_id is not None:
            prev_corr = seen_corr_by_id.get(durable_id)
            if prev_corr is not None and prev_corr != ev.correlation_id:
                return EvidenceValidationResult(
                    evidence=ev,
                    status=EligibilityStatus.INELIGIBLE_PROVENANCE,
                    reason="Contradictory correlation_id observed for the same durable ID.",
                )
            seen_corr_by_id[durable_id] = ev.correlation_id

        # 4. Duplicate / replay detection
        dedup_key = (ev.source_type.value, durable_id)
        if dedup_key in seen_keys:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_DUPLICATE,
                reason="Duplicate or replayed evidence record.",
            )
        seen_keys.add(dedup_key)

        # 5. Synthetic / diagnostic exclusion
        if self._exclude_synthetic and ev.synthetic:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_SYNTHETIC,
                reason="Synthetic or diagnostic run excluded from policy learning.",
            )

        # 6. Policy version compatibility
        if (
            self._allowed_policy_versions is not None
            and ev.policy_version not in self._allowed_policy_versions
        ):
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_STALE_POLICY,
                reason=f"Policy version {ev.policy_version!r} is outside allowed evaluation versions.",
            )

        # 7. Structural completeness & numeric sanity
        if (
            not _clean_token(ev.task_category)
            or not _clean_token(ev.selected_profile)
            or not _clean_token(ev.provider)
            or not _clean_token(ev.model_name)
            or ev.task_category == "unknown"
            or ev.model_name == "unknown"
        ):
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_INCOMPLETE,
                reason="Incomplete routing/cohort metadata.",
            )
        if ev.latency_ms is not None and (not math.isfinite(ev.latency_ms) or ev.latency_ms < 0.0):
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_INCOMPLETE,
                reason="Invalid non-finite or negative latency_ms.",
            )

        # 8. Outcome & verification gating
        outcome = (ev.outcome or "").strip().lower()
        if outcome in _NON_LEARNING_OUTCOMES or not outcome:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_OUTCOME,
                reason=f"Outcome {outcome!r} is non-terminal or excluded from learning.",
            )
        if outcome == "verification_failed":
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_UNVERIFIED,
                reason="Verification failure is not attributed as an intrinsic route failure.",
            )
        if ev.source_type == EvidenceSourceType.TOOL_EXECUTION and outcome in _POSITIVE_OUTCOMES:
            if ev.verification_status != "passed":
                return EvidenceValidationResult(
                    evidence=ev,
                    status=EligibilityStatus.INELIGIBLE_UNVERIFIED,
                    reason="Unverified ToolExecution outcome cannot influence positive recommendations.",
                )

        if outcome in _POSITIVE_OUTCOMES:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.ELIGIBLE,
                reason="Verified/completed positive execution evidence.",
                positive_eligible=True,
                negative_eligible=False,
            )

        if outcome in _NEGATIVE_OUTCOMES:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.ELIGIBLE,
                reason="Trustworthy negative execution/timeout evidence.",
                positive_eligible=False,
                negative_eligible=True,
            )

        return EvidenceValidationResult(
            evidence=ev,
            status=EligibilityStatus.INELIGIBLE_OUTCOME,
            reason=f"Unrecognized outcome {outcome!r} rejected fail-closed.",
        )
