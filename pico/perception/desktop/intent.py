"""Single-use, short-lived ObservationIntent and one-time native indicator management for P11.5."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from pico.core.config import settings
from pico.core.errors import AuthorizationError


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class CaptureMode(str, Enum):
    """Distinguishable desktop capture modes."""

    ACTIVE_WINDOW = "active_window"
    FULL_SCREEN = "full_screen"


@dataclass
class NativeIndicatorState:
    """Server-side record of a verified one-time native companion ObservingDesktop indicator."""

    ack_id: str | None = None
    active: bool = False
    capture_mode: CaptureMode = CaptureMode.ACTIVE_WINDOW
    acknowledged_at: datetime | None = None
    expires_at: datetime | None = None
    acknowledged_by: str | None = None
    consumed_for_intent: bool = False


@dataclass
class ObservationIntent:
    """Ephemeral, single-use record of explicit human capture intent.

    Bound to one authenticated operator, one capture mode, one unique native
    bridge acknowledgment ID, and a short TTL (<= 5s).
    """

    intent_id: str
    acknowledgment_id: str
    operator_id: str
    capture_mode: CaptureMode
    indicator_acknowledged: bool
    created_at: datetime
    expires_at: datetime
    used: bool = False
    capture_completed: bool = False
    cancelled: bool = False
    completed: bool = False


class ObservationIntentManager:
    """Thread-safe, replay-protected manager for one-time acknowledgments and ObservationIntents."""

    def __init__(self, max_ttl_seconds: int | None = None) -> None:
        self._lock = threading.Lock()
        self._intents: dict[str, ObservationIntent] = {}
        self._used_ack_ids: set[str] = set()
        self._max_ttl = max_ttl_seconds or settings.DESKTOP_OBSERVATION_INTENT_TTL_SECONDS
        self._indicator = NativeIndicatorState()

    def _prune_expired_locked(self, now: datetime) -> None:
        expired = [k for k, v in self._intents.items() if now > v.expires_at + timedelta(seconds=60)]
        for k in expired:
            del self._intents[k]
        if len(self._used_ack_ids) > 1024:
            self._used_ack_ids.clear()

    def _clear_indicator_locked(self) -> None:
        self._indicator = NativeIndicatorState()

    def acknowledge_native_indicator(
        self,
        *,
        bridge_principal: str,
        capture_mode: CaptureMode = CaptureMode.ACTIVE_WINDOW,
        ttl_seconds: int = 10,
    ) -> NativeIndicatorState:
        """Record a fresh one-time native companion ObservingDesktop indicator acknowledgment.

        Must ONLY be called by a verified native bridge caller (`desktop_bridge` via
        `X-Pico-Bridge-Proof: v2`). Generates a unique `ack_id` usable for at most one intent.
        """
        if bridge_principal != "desktop_bridge":
            raise AuthorizationError("Only verified native desktop bridge may acknowledge capture indicator.")
        if capture_mode != CaptureMode.ACTIVE_WINDOW:
            raise AuthorizationError("Full-screen capture is unsupported and cannot be acknowledged.")

        now = utc_now()
        bounded_ttl = min(max(1, ttl_seconds), 15)
        ack_id = f"ack_{uuid.uuid4().hex[:16]}"
        with self._lock:
            self._indicator = NativeIndicatorState(
                ack_id=ack_id,
                active=True,
                capture_mode=capture_mode,
                acknowledged_at=now,
                expires_at=now + timedelta(seconds=bounded_ttl),
                acknowledged_by=bridge_principal,
                consumed_for_intent=False,
            )
            return self._indicator

    def clear_native_indicator(self, *, expected_ack_id: str | None = None) -> None:
        """Clear active native companion capture indicator state.

        When ``expected_ack_id`` is provided, only clear if the active indicator still
        matches that acknowledgment ID so a finishing operation never clears a newer one.
        """
        with self._lock:
            if expected_ack_id is not None and self._indicator.ack_id != expected_ack_id:
                return
            self._clear_indicator_locked()

    def is_native_indicator_active(self, capture_mode: CaptureMode = CaptureMode.ACTIVE_WINDOW) -> bool:
        """Return True iff a verified, unexpired native indicator is active for capture_mode."""
        now = utc_now()
        with self._lock:
            if not self._indicator.active or self._indicator.expires_at is None:
                return False
            if now > self._indicator.expires_at:
                self._clear_indicator_locked()
                return False
            return (
                self._indicator.acknowledged_by == "desktop_bridge"
                and self._indicator.capture_mode == capture_mode
            )

    def issue_intent(
        self,
        *,
        operator_id: str,
        acknowledgment_id: str,
        capture_mode: CaptureMode = CaptureMode.ACTIVE_WINDOW,
        ttl_seconds: int | None = None,
    ) -> ObservationIntent:
        """Issue exactly one ObservationIntent by atomically consuming a unique native acknowledgment."""
        if not settings.PERCEPTION_ENABLED or not settings.DESKTOP_CAPTURE_ENABLED:
            raise AuthorizationError("Desktop screen capture is disabled by default.")

        if capture_mode != CaptureMode.ACTIVE_WINDOW:
            raise AuthorizationError(
                "Full-screen capture is unsupported and disabled. Only active-window capture is permitted."
            )

        if not operator_id or not operator_id.strip():
            raise AuthorizationError("Authenticated operator identity is required for ObservationIntent.")

        clean_ack = (acknowledgment_id or "").strip()
        if not clean_ack:
            raise AuthorizationError("Native indicator acknowledgment_id is required.")

        now = utc_now()
        with self._lock:
            if clean_ack in self._used_ack_ids:
                raise AuthorizationError(
                    "Native indicator acknowledgment replay rejected: already consumed."
                )

            if (
                not self._indicator.active
                or self._indicator.expires_at is None
                or now > self._indicator.expires_at
                or self._indicator.acknowledged_by != "desktop_bridge"
                or self._indicator.capture_mode != capture_mode
            ):
                self._clear_indicator_locked()
                raise AuthorizationError(
                    "Verified native desktop companion ObservingDesktop indicator is not active."
                )

            if self._indicator.ack_id != clean_ack:
                raise AuthorizationError("Acknowledgment ID does not match active native capture indicator.")

            if self._indicator.consumed_for_intent:
                raise AuthorizationError(
                    "Native indicator acknowledgment already issued an ObservationIntent."
                )

            # Atomically consume acknowledgment for intent issuance while keeping indicator visible during capture
            self._indicator.consumed_for_intent = True
            self._used_ack_ids.add(clean_ack)

            effective_ttl = min(max(1, ttl_seconds or self._max_ttl), self._max_ttl)
            intent = ObservationIntent(
                intent_id=f"obs_{uuid.uuid4().hex[:16]}",
                acknowledgment_id=clean_ack,
                operator_id=operator_id.strip(),
                capture_mode=capture_mode,
                indicator_acknowledged=True,
                created_at=now,
                expires_at=now + timedelta(seconds=effective_ttl),
            )
            self._prune_expired_locked(now)
            self._intents[intent.intent_id] = intent
            return intent

    def consume_intent(
        self,
        *,
        intent_id: str,
        operator_id: str,
        capture_mode: CaptureMode,
    ) -> ObservationIntent:
        """Atomically validate and consume a single-use ObservationIntent."""
        if not settings.PERCEPTION_ENABLED or not settings.DESKTOP_CAPTURE_ENABLED:
            raise AuthorizationError("Desktop screen capture is disabled.")

        if capture_mode != CaptureMode.ACTIVE_WINDOW:
            raise AuthorizationError("Full-screen capture is unsupported and disabled.")

        if not intent_id or not intent_id.strip():
            raise AuthorizationError("Explicit ObservationIntent is required for screen capture.")

        now = utc_now()
        with self._lock:
            intent = self._intents.get(intent_id.strip())
            if intent is None:
                raise AuthorizationError("Unknown or expired ObservationIntent.")
            if intent.cancelled:
                raise AuthorizationError("ObservationIntent was cancelled by the user.")
            if intent.used:
                raise AuthorizationError("ObservationIntent replay rejected: intent has already been consumed.")
            if now > intent.expires_at:
                raise AuthorizationError("ObservationIntent has expired.")
            if intent.operator_id != operator_id.strip():
                raise AuthorizationError("ObservationIntent operator binding mismatch.")
            if intent.capture_mode != capture_mode:
                raise AuthorizationError(
                    f"ObservationIntent mode '{intent.capture_mode.value}' does not match requested mode '{capture_mode.value}'."
                )
            if (
                not self._indicator.active
                or self._indicator.expires_at is None
                or now > self._indicator.expires_at
                or self._indicator.acknowledged_by != "desktop_bridge"
            ):
                self._clear_indicator_locked()
                raise AuthorizationError(
                    "Verified native desktop companion ObservingDesktop indicator is no longer active."
                )
            if self._indicator.ack_id != intent.acknowledgment_id:
                raise AuthorizationError(
                    "Verified native desktop companion ObservingDesktop indicator belongs to a newer acknowledgment."
                )

            intent.used = True
            return intent

    def cancel_intent(self, intent_id: str, *, operator_id: str) -> ObservationIntent:
        """Cancel an ObservationIntent strictly owned by operator_id and clear indicator."""
        if not operator_id or not operator_id.strip():
            raise AuthorizationError("Authenticated operator identity is required to cancel ObservationIntent.")
        if not intent_id or not intent_id.strip():
            raise AuthorizationError("Unknown or expired ObservationIntent.")

        now = utc_now()
        with self._lock:
            intent = self._intents.get(intent_id.strip())
            if intent is None:
                raise AuthorizationError("Unknown or expired ObservationIntent.")
            if intent.operator_id != operator_id.strip():
                raise AuthorizationError(
                    "Cross-operator cancellation rejected: ObservationIntent belongs to another operator."
                )
            if not intent.used and now > intent.expires_at:
                raise AuthorizationError("ObservationIntent has expired and cannot be revived.")
            if intent.completed:
                raise AuthorizationError("ObservationIntent has already been completed.")

            intent.cancelled = True
            self._clear_indicator_locked()
            return intent

    def mark_capture_completed(self, intent_id: str) -> None:
        """Record that capture+OCR has finished for an intent while explanation may continue."""
        normalized_id = (intent_id or "").strip()
        if not normalized_id:
            return
        with self._lock:
            intent = self._intents.get(normalized_id)
            if intent is not None:
                intent.capture_completed = True

    def complete_intent(self, intent_id: str) -> None:
        """Mark an in-flight ObservationIntent as completed so it can no longer be cancelled."""
        normalized_id = (intent_id or "").strip()
        if not normalized_id:
            return
        with self._lock:
            intent = self._intents.get(normalized_id)
            if intent is not None:
                intent.completed = True

    def is_cancelled(self, intent_id: str) -> bool:
        """Check whether a given ObservationIntent has been cancelled."""
        normalized_id = (intent_id or "").strip()
        if not normalized_id:
            return False
        with self._lock:
            intent = self._intents.get(normalized_id)
            return bool(intent and intent.cancelled)

    def get_intent_status(self, intent_id: str, *, operator_id: str) -> dict[str, bool | str]:
        """Return intent-scoped capture-indicator and lifecycle status for the owning operator."""
        if not operator_id or not operator_id.strip():
            raise AuthorizationError("Authenticated operator identity is required.")
        normalized_id = (intent_id or "").strip()
        if not normalized_id:
            raise AuthorizationError("Unknown or expired ObservationIntent.")

        now = utc_now()
        with self._lock:
            intent = self._intents.get(normalized_id)
            if intent is None:
                raise AuthorizationError("Unknown or expired ObservationIntent.")
            if intent.operator_id != operator_id.strip():
                raise AuthorizationError("ObservationIntent operator binding mismatch.")

            indicator_active = (
                (not intent.capture_completed)
                and (not intent.cancelled)
                and (not intent.completed)
                and self._indicator.active
                and self._indicator.expires_at is not None
                and now <= self._indicator.expires_at
                and self._indicator.acknowledged_by == "desktop_bridge"
                and self._indicator.ack_id == intent.acknowledgment_id
            )
            return {
                "intent_id": intent.intent_id,
                "capture_completed": intent.capture_completed,
                "capture_indicator_active": indicator_active,
                "completed": intent.completed,
                "cancelled": intent.cancelled,
            }
