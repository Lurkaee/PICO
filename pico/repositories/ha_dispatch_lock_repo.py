import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from pico.models.ha_dispatch_lock import HomeAssistantEntityDispatchLock


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class HomeAssistantDispatchLockRepository:
    """Cross-process durable per-entity dispatch lock and uncertain-hold repository."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_lock(self, entity_id: str) -> HomeAssistantEntityDispatchLock | None:
        stmt = select(HomeAssistantEntityDispatchLock).where(HomeAssistantEntityDispatchLock.entity_id == entity_id)
        return self.db.execute(stmt).scalar_one_or_none()

    def acquire_lock(
        self,
        *,
        entity_id: str,
        execution_id: str,
        lease_seconds: float = 30.0,
        reason: str = "Active climate fan-mode dispatch",
    ) -> str | None:
        """Attempt to atomically acquire a cross-process lock for entity_id.

        Returns an owner_token string if acquired, or None if held by another active execution
        or locked in 'uncertain_hold'. Expired 'held' leases are reclaimed atomically.
        """
        now = utc_now()
        expires_at = now + timedelta(seconds=max(1.0, lease_seconds))
        token = f"lock_{uuid.uuid4().hex}"

        existing = self.get_lock(entity_id)
        if existing is None:
            row = HomeAssistantEntityDispatchLock(
                entity_id=entity_id,
                owner_execution_id=execution_id,
                owner_token=token,
                status="held",
                acquired_at=now,
                expires_at=expires_at,
                reason=reason,
            )
            try:
                self.db.add(row)
                self.db.flush()
                self.db.commit()
                return token
            except IntegrityError:
                self.db.rollback()
                # Concurrent writer inserted first; fall through to conditional reclaim check

        # Conditional takeover ONLY if status == 'held' AND lease expired (never auto-release 'uncertain_hold')
        stmt = (
            update(HomeAssistantEntityDispatchLock)
            .where(
                HomeAssistantEntityDispatchLock.entity_id == entity_id,
                HomeAssistantEntityDispatchLock.status == "held",
                HomeAssistantEntityDispatchLock.expires_at <= now,
            )
            .values(
                owner_execution_id=execution_id,
                owner_token=token,
                status="held",
                acquired_at=now,
                expires_at=expires_at,
                reason=reason,
            )
            .execution_options(synchronize_session=False)
        )
        res = self.db.execute(stmt)
        self.db.commit()
        if res.rowcount == 1:
            return token
        return None

    def mark_dispatching(
        self,
        *,
        entity_id: str,
        owner_token: str,
    ) -> bool:
        """Transition a 'held' preflight lock to non-reclaimable 'dispatching' immediately before POST."""
        stmt = (
            update(HomeAssistantEntityDispatchLock)
            .where(
                HomeAssistantEntityDispatchLock.entity_id == entity_id,
                HomeAssistantEntityDispatchLock.owner_token == owner_token,
                HomeAssistantEntityDispatchLock.status == "held",
            )
            .values(status="dispatching")
            .execution_options(synchronize_session=False)
        )
        res = self.db.execute(stmt)
        self.db.commit()
        return res.rowcount == 1

    def mark_uncertain_hold(
        self,
        *,
        entity_id: str,
        owner_token: str,
        reason: str,
    ) -> bool:
        """Transition an active held/dispatching lock to 'uncertain_hold' after an ambiguous dispatch."""
        now = utc_now()
        stmt = (
            update(HomeAssistantEntityDispatchLock)
            .where(
                HomeAssistantEntityDispatchLock.entity_id == entity_id,
                HomeAssistantEntityDispatchLock.owner_token == owner_token,
                HomeAssistantEntityDispatchLock.status.in_(("held", "dispatching")),
            )
            .values(
                status="uncertain_hold",
                expires_at=now,
                reason=reason,
            )
            .execution_options(synchronize_session=False)
        )
        res = self.db.execute(stmt)
        self.db.commit()
        return res.rowcount == 1

    def release_lock(
        self,
        *,
        entity_id: str,
        owner_token: str,
        allow_uncertain_release: bool = False,
    ) -> bool:
        """Release the lock only if owned by owner_token (and not in uncertain_hold unless explicitly reconciled)."""
        allowed_statuses = (
            ("held", "dispatching", "uncertain_hold") if allow_uncertain_release else ("held", "dispatching")
        )
        stmt = (
            delete(HomeAssistantEntityDispatchLock)
            .where(
                HomeAssistantEntityDispatchLock.entity_id == entity_id,
                HomeAssistantEntityDispatchLock.owner_token == owner_token,
                HomeAssistantEntityDispatchLock.status.in_(allowed_statuses),
            )
            .execution_options(synchronize_session=False)
        )
        res = self.db.execute(stmt)
        self.db.commit()
        return res.rowcount == 1

    def reconcile_uncertain_hold(self, *, entity_id: str, owner_token: str | None = None) -> bool:
        """Explicitly clear an 'uncertain_hold' lock after manual or verified reconciliation."""
        conditions = [
            HomeAssistantEntityDispatchLock.entity_id == entity_id,
            HomeAssistantEntityDispatchLock.status == "uncertain_hold",
        ]
        if owner_token is not None:
            conditions.append(HomeAssistantEntityDispatchLock.owner_token == owner_token)
        stmt = delete(HomeAssistantEntityDispatchLock).where(*conditions).execution_options(synchronize_session=False)
        res = self.db.execute(stmt)
        self.db.commit()
        return res.rowcount == 1
