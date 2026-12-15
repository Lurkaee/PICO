import json
import uuid
from datetime import datetime, timezone
from typing import Any
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from pico.models.event_ledger import LedgerEvent
from pico.models.tool_execution import ToolExecution
from pico.repositories.base import BaseRepository
from pico.repositories.event_ledger_repo import redact_payload


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ToolExecutionRepository(BaseRepository[ToolExecution]):
    VALID_STATUSES = {
        "queued",
        "awaiting_approval",
        "running",
        "verifying",
        "succeeded",
        "failed",
        "cancelled",
        "timed_out",
        "verification_failed",
        "retry_scheduled",
    }

    def __init__(self, db: Session) -> None:
        super().__init__(db)

    def get_by_id(self, item_id: str) -> ToolExecution | None:
        stmt = select(ToolExecution).where(ToolExecution.id == item_id)
        return self.db.execute(stmt).scalar_one_or_none()

    def create(
        self,
        capability_id: str,
        input_json: dict[str, Any],
        input_digest: str,
        capability_version: str = "1.0.0",
        task_id: str | None = None,
        session_id: str | None = None,
        idempotency_key: str | None = None,
        status: str = "queued",
        required_permission: str | None = None,
        timeout_seconds: float = 10.0,
        max_retries: int = 0,
        data_classification: str = "INTERNAL",
        metadata_json: dict[str, Any] | None = None,
    ) -> ToolExecution:
        now = utc_now()
        item = ToolExecution(
            id=f"exec_{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            session_id=session_id,
            capability_id=capability_id,
            capability_version=capability_version,
            status=status,
            idempotency_key=idempotency_key,
            input_json=input_json,
            input_digest=input_digest,
            required_permission=required_permission,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            data_classification=data_classification,
            queued_at=now,
            created_at=now,
            updated_at=now,
            metadata_json=metadata_json,
        )
        self.db.add(item)
        self.db.commit()
        self.db.refresh(item)
        return item

    def get_by_idempotency_key(self, key: str) -> ToolExecution | None:
        stmt = select(ToolExecution).where(ToolExecution.idempotency_key == key)
        return self.db.execute(stmt).scalar_one_or_none()

    def update_status(
        self,
        execution_id: str,
        status: str,
        output_json: dict[str, Any] | None = None,
        error_message: str | None = None,
        error_details_json: dict[str, Any] | None = None,
        verification_status: str | None = None,
        verification_details_json: dict[str, Any] | None = None,
        increment_retry: bool = False,
        metadata_json: dict[str, Any] | None = None,
    ) -> ToolExecution | None:
        item = self.get_by_id(execution_id)
        if not item:
            return None

        now = utc_now()
        item.status = status
        item.updated_at = now

        if status == "running" and not item.started_at:
            item.started_at = now
        elif status in ("succeeded", "failed", "cancelled", "timed_out", "verification_failed"):
            item.completed_at = now

        if output_json is not None:
            item.output_json = output_json
        if error_message is not None:
            item.error_message = error_message
        if error_details_json is not None:
            item.error_details_json = error_details_json
        if verification_status is not None:
            item.verification_status = verification_status
        if verification_details_json is not None:
            item.verification_details_json = verification_details_json
        if metadata_json is not None:
            item.metadata_json = metadata_json
        if increment_retry:
            item.retry_count += 1

        self.db.commit()
        self.db.refresh(item)
        return item

    def claim_for_execution(
        self,
        execution_id: str,
        expected_digest: str,
        expected_input: dict[str, Any] | None = None,
        expected_approval_digest: str | None = None,
        expected_statuses: tuple[str, ...] = ("queued", "retry_scheduled"),
        is_consequential: bool = False,
        metadata_json: dict[str, Any] | None = None,
    ) -> ToolExecution | None:
        """
        Atomically transition an execution from queued/retry_scheduled to running.
        Uses a database-level compare-and-set WHERE clause to guarantee single-winner
        execution claiming across concurrent requests, engine instances, and processes.
        Binds the claim to the exact persisted input snapshot, input digest, and approval digest.
        """
        now = utc_now()
        stmt = (
            update(ToolExecution)
            .where(
                ToolExecution.id == execution_id,
                ToolExecution.status.in_(expected_statuses),
                ToolExecution.input_digest == expected_digest,
            )
        )
        if expected_approval_digest is not None:
            stmt = stmt.where(ToolExecution.approval_input_digest == expected_approval_digest)

        if expected_input is not None:
            stmt = stmt.where(ToolExecution.input_json == expected_input)

        if is_consequential:
            stmt = stmt.where(
                or_(
                    ToolExecution.metadata_json.is_(None),
                    ~ToolExecution.metadata_json.contains("dispatch_consumed"),
                )
            )

        values_to_update: dict[str, Any] = {
            "status": "running",
            "updated_at": now,
            "started_at": func.coalesce(ToolExecution.started_at, now),
        }
        if metadata_json is not None:
            values_to_update["metadata_json"] = metadata_json

        stmt = stmt.values(**values_to_update)
        result = self.db.execute(stmt)
        self.db.commit()

        if result.rowcount != 1:
            return None

        self.db.expire_all()
        item = self.get_by_id(execution_id)
        return item

    def invalidate_queued_approval_atomically(
        self,
        *,
        execution_id: str,
        expected_digest: str,
        expected_approval_digest: str | None,
        reason: str,
        correlation_id: str | None = None,
        task_id: str | None = None,
        capability_id: str | None = None,
        capability_version: str | None = None,
        data_classification: str = "INTERNAL",
        metadata_json: dict[str, Any] | None = None,
        ledger_payload: dict[str, Any] | None = None,
        is_consequential: bool = True,
        expected_statuses: tuple[str, ...] = ("queued", "retry_scheduled"),
    ) -> ToolExecution | None:
        """Conditionally invalidate a queued approval and record authorization_denied in one transaction.

        Returns the updated ToolExecution if the conditional transition succeeded, or None if a
        competing execution already claimed/transitioned the row. Rolls back both state and
        ledger changes on any error.
        """
        now = utc_now()
        updated_metadata = dict(metadata_json or {})
        updated_metadata["approval_invalidated"] = True
        updated_metadata["approval_invalidated_at"] = now.isoformat()
        updated_metadata["approval_invalidation_reason"] = reason

        stmt = (
            update(ToolExecution)
            .where(
                ToolExecution.id == execution_id,
                ToolExecution.status.in_(expected_statuses),
                ToolExecution.input_digest == expected_digest,
            )
        )
        if expected_approval_digest is not None:
            stmt = stmt.where(ToolExecution.approval_input_digest == expected_approval_digest)
        if is_consequential:
            stmt = stmt.where(
                or_(
                    ToolExecution.metadata_json.is_(None),
                    ~ToolExecution.metadata_json.contains("dispatch_consumed"),
                )
            )
        stmt = stmt.values(
            status="failed",
            error_message=reason,
            completed_at=now,
            updated_at=now,
            metadata_json=updated_metadata,
        )

        try:
            result = self.db.execute(stmt)
            if result.rowcount == 1:
                safe_payload = redact_payload(ledger_payload) if ledger_payload else None
                event = LedgerEvent(
                    id=f"evt_{uuid.uuid4().hex[:12]}",
                    execution_id=execution_id,
                    task_id=task_id,
                    correlation_id=correlation_id,
                    event_type="authorization_denied",
                    capability_id=capability_id,
                    capability_version=capability_version,
                    payload_json=safe_payload,
                    data_classification=data_classification,
                    occurred_at=now,
                    created_at=now,
                )
                self.db.add(event)
                self.db.flush()
                self.db.commit()
                self.db.expire_all()
                return self.get_by_id(execution_id)

            self.db.rollback()
            audit_payload = redact_payload(
                {
                    "reason": (
                        f"Policy rejection did not invalidate execution '{execution_id}' "
                        "because it was already claimed or transitioned."
                    ),
                    "policy_reason": reason,
                    "approval_invalidated": False,
                }
            )
            audit_event = LedgerEvent(
                id=f"evt_{uuid.uuid4().hex[:12]}",
                execution_id=execution_id,
                task_id=task_id,
                correlation_id=correlation_id,
                event_type="authorization_denied",
                capability_id=capability_id,
                capability_version=capability_version,
                payload_json=audit_payload,
                data_classification=data_classification,
                occurred_at=now,
                created_at=now,
            )
            self.db.add(audit_event)
            self.db.flush()
            self.db.commit()
            return None
        except Exception:
            self.db.rollback()
            raise

    def record_approval(
        self,
        execution_id: str,
        approver: str,
        input_digest: str,
        metadata_json: dict[str, Any] | None = None,
    ) -> ToolExecution | None:
        item = self.get_by_id(execution_id)
        if not item:
            return None

        now = utc_now()
        item.approved_by = approver
        item.approved_at = now
        item.approval_input_digest = input_digest
        item.status = "queued"
        item.updated_at = now
        if metadata_json is not None:
            item.metadata_json = metadata_json
        self.db.commit()
        self.db.refresh(item)
        return item

    def list(
        self,
        status: str | None = None,
        capability_id: str | None = None,
        task_id: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ToolExecution]:
        stmt = select(ToolExecution)
        if status is not None:
            if "," in status:
                statuses = [s.strip() for s in status.split(",") if s.strip()]
                stmt = stmt.where(ToolExecution.status.in_(statuses))
            else:
                stmt = stmt.where(ToolExecution.status == status)
        if capability_id is not None:
            stmt = stmt.where(ToolExecution.capability_id == capability_id)
        if task_id is not None:
            stmt = stmt.where(ToolExecution.task_id == task_id)
        if session_id is not None:
            stmt = stmt.where(ToolExecution.session_id == session_id)

        stmt = stmt.order_by(ToolExecution.created_at.desc()).limit(limit).offset(offset)
        return list(self.db.execute(stmt).scalars().all())

    def count(self, status: str | None = None) -> int:
        stmt = select(func.count()).select_from(ToolExecution)
        if status is not None:
            if "," in status:
                statuses = [s.strip() for s in status.split(",") if s.strip()]
                stmt = stmt.where(ToolExecution.status.in_(statuses))
            else:
                stmt = stmt.where(ToolExecution.status == status)
        return self.db.execute(stmt).scalar_one()
