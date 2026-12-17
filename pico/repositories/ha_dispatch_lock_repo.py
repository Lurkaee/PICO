import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterator

from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from pico.models.ha_dispatch_lock import HomeAssistantEntityDispatchLock


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class HomeAssistantDispatchLockRepository:
    """Cross-process durable per-entity dispatch lock and uncertain-hold repository."""

    def __init__(self, db: Session) -> None:
        self.db = db

    @contextmanager
    def _sqlite_busy_timeout(self, busy_timeout_ms: int | None) -> Iterator[None]:
        """Temporarily bound SQLite busy_timeout for lock operations when running on SQLite."""
        bind = self.db.get_bind()
        if busy_timeout_ms is None or bind is None or bind.dialect.name != "sqlite":
            yield
            return
        bounded_ms = max(10, int(busy_timeout_ms))
        prev_ms: int | None = None
        try:
            prev_ms = self.db.execute(text("PRAGMA busy_timeout")).scalar()
            self.db.execute(text(f"PRAGMA busy_timeout = {bounded_ms}"))
        except Exception:
            prev_ms = None
        try:
            yield
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass
            raise
        finally:
            if prev_ms is not None:
                try:
                    self.db.execute(text(f"PRAGMA busy_timeout = {int(prev_ms)}"))
                except Exception:
                    pass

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
        busy_timeout_ms: int | None = None,
    ) -> str | None:
        """Attempt to atomically acquire a cross-process lock for entity_id.

        Returns an owner_token string if acquired, or None if held by another active execution
        or locked in 'uncertain_hold'. Expired 'held' leases are reclaimed atomically.
        """
        with self._sqlite_busy_timeout(busy_timeout_ms):
            return self._acquire_lock_impl(
                entity_id=entity_id,
                execution_id=execution_id,
                lease_seconds=lease_seconds,
                reason=reason,
            )

    def _acquire_lock_impl(
        self,
        *,
        entity_id: str,
        execution_id: str,
        lease_seconds: float,
        reason: str,
    ) -> str | None:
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
        busy_timeout_ms: int | None = None,
    ) -> bool:
        """Transition a 'held' preflight lock to non-reclaimable 'dispatching' immediately before POST."""
        with self._sqlite_busy_timeout(busy_timeout_ms):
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
        busy_timeout_ms: int | None = None,
    ) -> bool:
        """Transition an active held/dispatching lock to 'uncertain_hold' after an ambiguous dispatch."""
        now = utc_now()
        with self._sqlite_busy_timeout(busy_timeout_ms):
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
        busy_timeout_ms: int | None = None,
    ) -> bool:
        """Release the lock only if owned by owner_token (and not in uncertain_hold unless explicitly reconciled)."""
        allowed_statuses = (
            ("held", "dispatching", "uncertain_hold") if allow_uncertain_release else ("held", "dispatching")
        )
        with self._sqlite_busy_timeout(busy_timeout_ms):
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

    def reconcile_uncertain_hold(
        self,
        *,
        entity_id: str,
        owner_token: str | None = None,
        allow_dispatching: bool = False,
        busy_timeout_ms: int | None = None,
    ) -> bool:
        """Explicitly clear an 'uncertain_hold' (or stalled 'dispatching') lock after verified reconciliation."""
        target_statuses = ("uncertain_hold", "dispatching") if allow_dispatching else ("uncertain_hold",)
        conditions = [
            HomeAssistantEntityDispatchLock.entity_id == entity_id,
            HomeAssistantEntityDispatchLock.status.in_(target_statuses),
        ]
        if owner_token is not None:
            conditions.append(HomeAssistantEntityDispatchLock.owner_token == owner_token)
        with self._sqlite_busy_timeout(busy_timeout_ms):
            stmt = (
                delete(HomeAssistantEntityDispatchLock).where(*conditions).execution_options(synchronize_session=False)
            )
            res = self.db.execute(stmt)
            self.db.commit()
            return res.rowcount == 1
