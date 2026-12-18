"""Authoritative evidence collection and strict eligibility validation for OJ-PICO-03."""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pico.core.classification import VALID_CLASSIFICATIONS
from pico.learning.models import (
    EligibilityStatus,
    EvidenceCollectionResult,
    EvidenceSourceType,
    EvidenceValidationBatch,
    EvidenceValidationResult,
    ExecutionEvidence,
)
from pico.models.routing_decision import RoutingDecision
from pico.models.tool_execution import ToolExecution

MAX_COLLECTION_LIMIT = 10_000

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
        "blocked",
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


def _validate_collection_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer.")
    if limit < 1 or limit > MAX_COLLECTION_LIMIT:
        raise ValueError(
            f"limit must be between 1 and {MAX_COLLECTION_LIMIT} (got {limit})."
        )
    return limit


def collect_from_routing_decisions_window(
    db: Session,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 5000,
) -> EvidenceCollectionResult:
    """Collect the most recent durable routing observations within a bounded window.

    Uses deterministic descending order ``(created_at DESC, id DESC)`` so that
    bounded queries always retrieve the newest eligible records, then returns
    them in chronological order ``(created_at ASC, id ASC)``. Never fabricates
    a missing ``policy_version`` or missing cohort compatibility fields.
    """
    bounded_limit = _validate_collection_limit(limit)

    filters = []
    if since is not None:
        filters.append(RoutingDecision.created_at >= since)
    if until is not None:
        filters.append(RoutingDecision.created_at <= until)

    count_stmt = select(func.count(RoutingDecision.id))
    stmt = select(RoutingDecision)
    if filters:
        count_stmt = count_stmt.where(*filters)
        stmt = stmt.where(*filters)

    total_matching = int(db.execute(count_stmt).scalar_one())
    stmt = stmt.order_by(
        RoutingDecision.created_at.desc(),
        RoutingDecision.id.desc(),
    ).limit(bounded_limit)

    rows = list(db.execute(stmt).scalars().all())
    rows.reverse()

    truncated = total_matching > len(rows)
    omitted_count = max(0, total_matching - len(rows))

    records: list[ExecutionEvidence] = []
    for row in rows:
        meta = row.metadata_json if isinstance(row.metadata_json, dict) else {}
        policy_version = _clean_token(meta.get("policy_version"))
        requested_profile_known = "requested_profile" in meta
        raw_req_profile = meta.get("requested_profile")
        if raw_req_profile is None:
            requested_profile = None
        else:
            cleaned_req = _clean_token(raw_req_profile)
            if cleaned_req is None:
                requested_profile_known = False
                requested_profile = None
            else:
                requested_profile = cleaned_req

        failure_category = _clean_token(meta.get("failure_category"))
        if failure_category is None and row.outcome in _NEGATIVE_OUTCOMES:
            failure_category = "provider_error" if row.outcome == "error" else row.outcome
        is_synthetic = bool(meta.get("synthetic")) or row.provider == "mock"
        records.append(
            ExecutionEvidence(
                evidence_id=f"rd:{row.id}",
                source_type=EvidenceSourceType.ROUTING_DECISION,
                authoritative=True,
                task_category=_clean_token(row.task_category),
                data_classification=(row.data_classification or "").strip().upper(),
                selected_profile=_clean_token(row.selected_profile),
                provider=_clean_token(row.provider),
                model_name=_clean_token(row.model_name),
                outcome=(row.outcome or "").strip().lower(),
                policy_version=policy_version,
                decision_rule=_clean_token(row.decision_rule),
                cloud_approved=row.cloud_approved if isinstance(row.cloud_approved, bool) else None,
                fallback_occurred=(
                    row.fallback_occurred if isinstance(row.fallback_occurred, bool) else None
                ),
                requested_profile=requested_profile,
                requested_profile_known=requested_profile_known,
                verification_status=None,
                failure_category=failure_category,
                latency_ms=row.latency_ms,
                prompt_tokens=row.prompt_tokens,
                completion_tokens=row.completion_tokens,
                synthetic=is_synthetic,
                decision_id=row.id,
                execution_id=_clean_token(meta.get("execution_id")),
                correlation_id=_clean_token(meta.get("correlation_id")),
                conversation_id=_clean_token(row.conversation_id),
                message_id=_clean_token(row.message_id),
                step_index=row.step_index if isinstance(row.step_index, int) else None,
                trace_id=None,
                occurred_at=row.created_at,
            )
        )

    return EvidenceCollectionResult(
        records=tuple(records),
        inspected_count=len(records),
        total_matching_count=total_matching,
        limit=bounded_limit,
        truncated=truncated,
        omitted_count=omitted_count,
        window_start=since,
        window_end=until,
        source_type=EvidenceSourceType.ROUTING_DECISION,
    )


def collect_from_routing_decisions(
    db: Session,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 5000,
) -> list[ExecutionEvidence]:
    """Collect the most recent durable routing observations as a list."""
    return list(
        collect_from_routing_decisions_window(
            db,
            since=since,
            until=until,
            limit=limit,
        ).records
    )


def collect_from_tool_executions_window(
    db: Session,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 5000,
) -> EvidenceCollectionResult:
    """Collect bounded capability execution records as supplementary metadata only.

    A ``ToolExecution`` does not represent a model-routing decision. This
    collector never manufactures pseudo-route fields (such as
    ``selected_profile="capability"``, ``provider="pico_engine"``, or
    ``model_name=capability_id``) and never fabricates a ``policy_version``.
    """
    bounded_limit = _validate_collection_limit(limit)

    filters = []
    if since is not None:
        filters.append(ToolExecution.created_at >= since)
    if until is not None:
        filters.append(ToolExecution.created_at <= until)

    count_stmt = select(func.count(ToolExecution.id))
    stmt = select(ToolExecution)
    if filters:
        count_stmt = count_stmt.where(*filters)
        stmt = stmt.where(*filters)

    total_matching = int(db.execute(count_stmt).scalar_one())
    stmt = stmt.order_by(
        ToolExecution.created_at.desc(),
        ToolExecution.id.desc(),
    ).limit(bounded_limit)

    rows = list(db.execute(stmt).scalars().all())
    rows.reverse()

    truncated = total_matching > len(rows)
    omitted_count = max(0, total_matching - len(rows))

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
                task_category=_clean_token(meta.get("task_category")),
                data_classification=(row.data_classification or "").strip().upper(),
                selected_profile=_clean_token(meta.get("selected_profile")),
                provider=_clean_token(meta.get("provider")),
                model_name=_clean_token(meta.get("model_name")),
                outcome=(row.status or "").strip().lower(),
                policy_version=_clean_token(meta.get("policy_version")),
                decision_rule=_clean_token(meta.get("decision_rule")),
                cloud_approved=(
                    meta.get("cloud_approved")
                    if isinstance(meta.get("cloud_approved"), bool)
                    else None
                ),
                fallback_occurred=(
                    meta.get("fallback_occurred")
                    if isinstance(meta.get("fallback_occurred"), bool)
                    else None
                ),
                requested_profile=_clean_token(meta.get("requested_profile")),
                requested_profile_known="requested_profile" in meta,
                verification_status=(row.verification_status or "").strip().lower() or None,
                failure_category=_clean_token(meta.get("failure_category")) or (
                    row.status if row.status in ("failed", "timed_out") else None
                ),
                latency_ms=latency_ms,
                prompt_tokens=None,
                completion_tokens=None,
                synthetic=is_synthetic,
                decision_id=_clean_token(meta.get("decision_id")),
                execution_id=row.id,
                correlation_id=_clean_token(meta.get("_obs_correlation_id")),
                conversation_id=_clean_token(meta.get("conversation_id")),
                message_id=_clean_token(meta.get("message_id")),
                step_index=meta.get("step_index") if isinstance(meta.get("step_index"), int) else None,
                trace_id=None,
                occurred_at=row.completed_at or row.created_at,
            )
        )

    return EvidenceCollectionResult(
        records=tuple(records),
        inspected_count=len(records),
        total_matching_count=total_matching,
        limit=bounded_limit,
        truncated=truncated,
        omitted_count=omitted_count,
        window_start=since,
        window_end=until,
        source_type=EvidenceSourceType.TOOL_EXECUTION,
    )


def collect_from_tool_executions(
    db: Session,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 5000,
) -> list[ExecutionEvidence]:
    """Collect durable ToolExecution supplementary records as a list."""
    return list(
        collect_from_tool_executions_window(
            db,
            since=since,
            until=until,
            limit=limit,
        ).records
    )


class EvidenceValidator:
    """Fail-closed eligibility validator for routing-policy learning evidence."""

    def __init__(
        self,
        *,
        allowed_classifications: frozenset[str] = frozenset({"PUBLIC", "INTERNAL"}),
        allowed_policy_versions: frozenset[str] | None = None,
        exclude_synthetic: bool = True,
        require_authoritative: bool = True,
        require_independence_provenance: bool = True,
        require_requested_profile: bool = False,
        max_records: int = 5000,
    ) -> None:
        for cls in allowed_classifications:
            if cls not in VALID_CLASSIFICATIONS:
                raise ValueError(f"Invalid allowed classification: {cls!r}")
            if cls in ("SENSITIVE", "SECRET"):
                raise ValueError(
                    f"Classification {cls!r} cannot be permitted for learning by default."
                )
        if max_records < 1 or max_records > MAX_COLLECTION_LIMIT:
            raise ValueError(
                f"max_records must be between 1 and {MAX_COLLECTION_LIMIT}."
            )
        self._allowed_classifications = allowed_classifications
        self._allowed_policy_versions = allowed_policy_versions
        self._exclude_synthetic = exclude_synthetic
        self._require_authoritative = require_authoritative
        self._require_independence_provenance = require_independence_provenance
        self._require_requested_profile = require_requested_profile
        self._max_records = max_records

    @property
    def max_records(self) -> int:
        return self._max_records

    def validate_batch_with_report(
        self,
        records: Iterable[ExecutionEvidence],
    ) -> EvidenceValidationBatch:
        """Validate a bounded batch and report whether records were omitted."""
        results: list[EvidenceValidationResult] = []
        seen_keys: set[tuple[str, str]] = set()
        seen_corr_by_id: dict[str, str] = {}
        omitted_count = 0

        for idx, ev in enumerate(records):
            if idx >= self._max_records:
                omitted_count += 1
                continue
            results.append(self._validate_one(ev, seen_keys, seen_corr_by_id))

        return EvidenceValidationBatch(
            results=tuple(results),
            inspected_count=len(results),
            limit=self._max_records,
            truncated=omitted_count > 0,
            omitted_count=omitted_count,
        )

    def validate_batch(
        self,
        records: Iterable[ExecutionEvidence],
    ) -> list[EvidenceValidationResult]:
        """Validate a bounded batch of ExecutionEvidence records deterministically."""
        return list(self.validate_batch_with_report(records).results)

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

        # 3. ToolExecution isolation: capability executions are not model-routing decisions
        if ev.source_type == EvidenceSourceType.TOOL_EXECUTION:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_UNCORRELATED_CAPABILITY,
                reason=(
                    "ToolExecution records represent capability executions and cannot "
                    "independently serve as model-routing evidence."
                ),
            )

        # 4. Provenance completeness and contradiction checks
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

        # 5. Duplicate / replay detection
        dedup_key = (ev.source_type.value, durable_id)
        if dedup_key in seen_keys:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_DUPLICATE,
                reason="Duplicate or replayed evidence record.",
            )
        seen_keys.add(dedup_key)

        # 6. Synthetic / diagnostic exclusion
        if self._exclude_synthetic and ev.synthetic:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_SYNTHETIC,
                reason="Synthetic or diagnostic run excluded from policy learning.",
            )

        # 7. Explicit policy version gate (never fabricate missing versions)
        cleaned_policy_version = _clean_token(ev.policy_version)
        if cleaned_policy_version is None or cleaned_policy_version == "unknown":
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_MISSING_POLICY_VERSION,
                reason="Missing or invalid policy_version; legacy unversioned records are ineligible.",
            )
        if (
            self._allowed_policy_versions is not None
            and cleaned_policy_version not in self._allowed_policy_versions
        ):
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_STALE_POLICY,
                reason=(
                    f"Policy version {cleaned_policy_version!r} is outside allowed evaluation versions."
                ),
            )

        # 8. Structural completeness & cohort compatibility metadata
        if (
            not _clean_token(ev.task_category)
            or not _clean_token(ev.selected_profile)
            or not _clean_token(ev.provider)
            or not _clean_token(ev.model_name)
            or ev.task_category == "unknown"
            or ev.model_name == "unknown"
            or not _clean_token(ev.decision_rule)
            or ev.decision_rule == "unknown"
            or not isinstance(ev.cloud_approved, bool)
            or not isinstance(ev.fallback_occurred, bool)
        ):
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_INCOMPLETE,
                reason=(
                    "Incomplete routing or cohort-compatibility metadata "
                    "(requires task_category, route identity, decision_rule, "
                    "cloud_approved, and fallback_occurred)."
                ),
            )
        if self._require_requested_profile and not ev.requested_profile_known:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_INCOMPLETE,
                reason="Missing requested_profile metadata required for cohort compatibility.",
            )
        if ev.latency_ms is not None and (not math.isfinite(ev.latency_ms) or ev.latency_ms < 0.0):
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_INCOMPLETE,
                reason="Invalid non-finite or negative latency_ms.",
            )

        # 9. Statistical independence provenance gate
        if self._require_independence_provenance and (
            not _clean_token(ev.conversation_id) or not _clean_token(ev.message_id)
        ):
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.INELIGIBLE_PROVENANCE,
                reason=(
                    "Missing conversation_id or message_id required to establish "
                    "an independent observation unit."
                ),
            )

        # 10. Outcome gating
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

        if outcome in _POSITIVE_OUTCOMES:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.ELIGIBLE,
                reason="Completed positive routing decision evidence.",
                positive_eligible=True,
                negative_eligible=False,
            )

        if outcome in _NEGATIVE_OUTCOMES:
            return EvidenceValidationResult(
                evidence=ev,
                status=EligibilityStatus.ELIGIBLE,
                reason="Trustworthy negative routing/timeout evidence.",
                positive_eligible=False,
                negative_eligible=True,
            )

        return EvidenceValidationResult(
            evidence=ev,
            status=EligibilityStatus.INELIGIBLE_OUTCOME,
            reason=f"Unrecognized outcome {outcome!r} rejected fail-closed.",
        )
