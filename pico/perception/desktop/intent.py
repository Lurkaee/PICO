"""Single-use, short-lived ObservationIntent management for P11.5 Desktop Perception."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum

from pico.core.config import settings
from pico.core.errors import AuthorizationError, ValidationError


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class CaptureMode(str, Enum):
    """Distinguishable desktop capture modes."""

    ACTIVE_WINDOW = "active_window"
    FULL_SCREEN = "full_screen"


@dataclass
class ObservationIntent:
    """Ephemeral, single-use record of explicit human capture intent.

    Not a bearer permission token: bound to one operator session, one capture
    mode, verified companion UI indicator acknowledgment, and a short TTL (<= 5s).
    """

    intent_id: str
    operator_id: str
    capture_mode: CaptureMode
    indicator_acknowledged: bool
    created_at: datetime
    expires_at: datetime
    used: bool = False
    cancelled: bool = False


class ObservationIntentManager:
    """Thread-safe, replay-protected manager for ObservationIntent records."""

    def __init__(self, max_ttl_seconds: int | None = None) -> None:
        self._lock = threading.Lock()
        self._intents: dict[str, ObservationIntent] = {}
        self._max_ttl = max_ttl_seconds or settings.DESKTOP_OBSERVATION_INTENT_TTL_SECONDS

    def _prune_expired_locked(self, now: datetime) -> None:
        expired = [k for k, v in self._intents.items() if now > v.expires_at + timedelta(seconds=60)]
        for k in expired:
            del self._intents[k]

    def issue_intent(
        self,
        *,
        operator_id: str,
        capture_mode: CaptureMode = CaptureMode.ACTIVE_WINDOW,
        indicator_acknowledged: bool = False,
        ttl_seconds: int | None = None,
    ) -> ObservationIntent:
        """Issue a single-use ObservationIntent after validating prerequisites."""
        if not settings.PERCEPTION_ENABLED or not settings.DESKTOP_CAPTURE_ENABLED:
            raise AuthorizationError("Desktop screen capture is disabled by default.")

        if capture_mode == CaptureMode.FULL_SCREEN and not settings.DESKTOP_FULL_SCREEN_CAPTURE_ENABLED:
            raise AuthorizationError(
                "Full-screen capture is disabled. Only active-window capture is permitted."
            )

        if not operator_id or not operator_id.strip():
            raise AuthorizationError("Authenticated operator identity is required for ObservationIntent.")

        if not indicator_acknowledged:
            raise AuthorizationError(
                "Capture indicator transition acknowledgment is required before issuing ObservationIntent."
            )

        effective_ttl = min(max(1, ttl_seconds or self._max_ttl), self._max_ttl)
        now = utc_now()
        intent = ObservationIntent(
            intent_id=f"obs_{uuid.uuid4().hex[:16]}",
            operator_id=operator_id.strip(),
            capture_mode=capture_mode,
            indicator_acknowledged=True,
            created_at=now,
            expires_at=now + timedelta(seconds=effective_ttl),
        )
        with self._lock:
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
            if capture_mode == CaptureMode.FULL_SCREEN and not settings.DESKTOP_FULL_SCREEN_CAPTURE_ENABLED:
                raise AuthorizationError("Full-screen capture is disabled.")
            if not intent.indicator_acknowledged:
                raise AuthorizationError("Capture indicator acknowledgment missing.")

            intent.used = True
            return intent

    def cancel_intent(self, intent_id: str) -> bool:
        """Immediately cancel an ObservationIntent if present."""
        if not intent_id:
            return False
        with self._lock:
            intent = self._intents.get(intent_id.strip())
            if intent is None:
                return False
            intent.cancelled = True
            return True

    def is_cancelled(self, intent_id: str) -> bool:
        """Check whether a given ObservationIntent has been cancelled."""
        with self._lock:
            intent = self._intents.get(intent_id)
            return bool(intent and intent.cancelled)
