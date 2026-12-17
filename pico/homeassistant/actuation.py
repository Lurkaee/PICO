import asyncio
import hashlib
import hmac
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import httpx

from pico.capabilities.base import VerificationResult
from pico.core.config import settings
from pico.core.errors import AuthorizationError, EntityNotFoundError, ValidationError
from pico.homeassistant.client import (
    ENTITY_ID_REGEX,
    ConnectionError,
    HomeAssistantClient,
)
from pico.homeassistant.climate import (
    HA_CLIMATE_FEATURE_FAN_MODE,
    HomeAssistantClimateService,
    compute_climate_fan_mode_allowlist_digest,
    parse_temperature_unit,
    validate_climate_allowlist,
    validate_climate_fan_mode_allowlist,
    validate_climate_mode_allowlist,
    validate_fan_mode_supported_features,
    validate_fan_mode_value,
    validate_hvac_mode_value,
    validate_observed_fan_modes,
    validate_observed_hvac_modes,
)
from pico.homeassistant.contracts import (
    ClimateActuationPlan,
    ClimateActuationResult,
    ClimateDualSetpointActuationPlan,
    ClimateDualSetpointActuationResult,
    ClimateFanModeActuationPlan,
    ClimateModeActuationPlan,
    SwitchActuationPlan,
    SwitchActuationResult,
    TestLightActuationPlan,
    TestLightActuationResult,
)

logger = logging.getLogger(__name__)

ALLOWED_SERVICES = {"turn_on", "turn_off"}
ALLOWED_TARGET_STATES = {"on", "off"}


def validate_approval_secret_configuration() -> str:
    """Validate that APPROVAL_SECRET_TOKEN is securely configured on the server.

    Required before any physical Home Assistant actuation dispatch can occur.
    Rejects None, empty strings, and whitespace-only strings.
    Fails closed with AuthorizationError.
    """
    secret = settings.APPROVAL_SECRET_TOKEN
    if not secret or not secret.strip():
        raise AuthorizationError(
            "Physical Home Assistant actuation dispatch fails closed: APPROVAL_SECRET_TOKEN is not configured on the server."
        )
    return secret.strip()


def validate_actuation_preconditions(
    target_entity_id: str | None = None,
    operation: str | None = None,
) -> str:
    """Validate all preconditions required before any physical actuation may occur.

    Returns the validated test light entity ID.
    Raises AuthorizationError or ValidationError if any invariant fails.
    """
    # 0. Mandatory physical actuation server-side configuration gate
    validate_approval_secret_configuration()

    # 1. Integration must be enabled
    if not settings.HOME_ASSISTANT_ENABLED:
        raise AuthorizationError("Home Assistant integration is disabled by configuration (HOME_ASSISTANT_ENABLED=false).")

    # 2. Access token must be configured
    if not settings.HOME_ASSISTANT_ACCESS_TOKEN or not settings.HOME_ASSISTANT_ACCESS_TOKEN.strip():
        raise AuthorizationError("Home Assistant access token is missing or empty.")

    # 3. Physical actuation must be explicitly enabled
    if not settings.HOME_ASSISTANT_ACTUATION_ENABLED:
        raise AuthorizationError(
            "Physical actuation is disabled by default. Set HOME_ASSISTANT_ACTUATION_ENABLED=true to enable."
        )

    # 4. Configured test light entity ID must be present and valid
    configured_light = settings.HOME_ASSISTANT_P7_TEST_LIGHT_ENTITY_ID
    if not configured_light or not configured_light.strip():
        raise ValidationError(
            "Home Assistant P7 test light entity ID is not configured (HOME_ASSISTANT_P7_TEST_LIGHT_ENTITY_ID). "
            "Actuation is refused without a designated target."
        )

    configured_light = configured_light.strip()
    if not ENTITY_ID_REGEX.match(configured_light):
        raise ValidationError(f"Invalid entity ID format for test light: '{configured_light}'.")

    if not configured_light.startswith("light."):
        domain = configured_light.split(".", 1)[0]
        raise ValidationError(
            f"Configured test light entity '{configured_light}' is in domain '{domain}'. "
            f"Only the 'light' domain is permitted for physical actuation in Milestone P7.3."
        )

    # 5. If caller provided target_entity_id, it must match configured test light exactly
    if target_entity_id is not None:
        clean_target = target_entity_id.strip()
        if clean_target != configured_light:
            raise ValidationError(
                f"Target entity '{clean_target}' does not match configured test light '{configured_light}'. "
                f"Actuation of arbitrary, model-chosen, or unconfigured entities is strictly prohibited."
            )

    # 6. If operation or target state provided, validate it
    if operation is not None:
        op = operation.strip().lower()
        if op == "toggle":
            raise ValidationError(
                "Operation 'toggle' is prohibited in Milestone P7.3 due to concurrency ambiguity. "
                "Use explicit 'on' or 'off' (turn_on or turn_off)."
            )
        if op not in ALLOWED_SERVICES and op not in ALLOWED_TARGET_STATES:
            raise ValidationError(
                f"Unsupported operation '{operation}'. Only explicit 'on' (turn_on) and 'off' (turn_off) are permitted."
            )

    return configured_light


class HomeAssistantActuationService:
    """Dedicated, narrowly scoped service for actuating the single configured Home Assistant test light.

    Enforces:
    1. Only the single configured test light can be targeted.
    2. Only explicit 'turn_on' and 'turn_off' operations are permitted.
    3. Stage A read-only WebSocket boundary is preserved (never used for writes).
    4. Outbound dispatch is through authenticated REST API with strict timeouts and no retries.
    5. Independent read-after-write verification confirms reported state.
    """

    def __init__(
        self,
        readonly_client: HomeAssistantClient | None = None,
        http_client: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        access_token: str | None = None,
    ) -> None:
        self._readonly_client = readonly_client or HomeAssistantClient(
            base_url=base_url,
            access_token=access_token,
        )
        self._http_client = http_client
        self._base_url = self._readonly_client._base_url
        self._access_token = access_token if access_token is not None else settings.HOME_ASSISTANT_ACCESS_TOKEN
        self._timeout = settings.HOME_ASSISTANT_ACTUATION_TIMEOUT_SECONDS
        self._dispatched_executions: set[str] = set()

    def _get_headers(self) -> dict[str, str]:
        if not self._access_token or not self._access_token.strip():
            raise AuthorizationError("Missing Home Assistant access token for actuation.")
        return {
            "Authorization": f"Bearer {self._access_token.strip()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client:
            return self._http_client
        return httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)

    async def create_plan(
        self,
        target_state: Literal["on", "off"],
        target_entity_id: str | None = None,
    ) -> TestLightActuationPlan:
        """Create a structured action plan without causing any physical action.

        Inspects the current reported state of the configured test light via read-only path.
        """
        test_light_id = validate_actuation_preconditions(
            target_entity_id=target_entity_id,
            operation=target_state,
        )

        # Read current state through established read-only client
        try:
            raw_state = await self._readonly_client.get_state(test_light_id)
            current_state = str(raw_state.get("state", "unknown")).lower()
        except Exception as exc:
            current_state = "unreachable"
            logger.warning("Could not read current state of test light: %s", exc)

        desired_state = target_state.strip().lower()
        service = f"turn_{desired_state}"
        is_mutation_needed = (current_state != desired_state) and (current_state != "unreachable")

        preconditions = [
            f"Configured test light '{test_light_id}' is reachable",
            f"Current state is '{current_state}'",
            "Physical actuation is explicitly enabled",
            "Human operator approval is granted",
        ]
        expected_postconditions = [
            f"Reported state of '{test_light_id}' equals '{desired_state}'",
            "State verified via independent read-only read-back",
        ]

        # Deterministic canonical payload for digest calculation
        canonical_dict = {
            "capability_id": "homeassistant.test_light_actuate",
            "entity_id": test_light_id,
            "target_state": desired_state,
            "service": service,
        }
        canonical_json = json.dumps(canonical_dict, sort_keys=True, separators=(",", ":"))
        input_digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(minutes=5)).isoformat()
        plan_id = f"plan_{hashlib.sha256((test_light_id + desired_state + now.isoformat()).encode('utf-8')).hexdigest()[:16]}"

        return TestLightActuationPlan(
            plan_id=plan_id,
            entity_id=test_light_id,
            requested_state=desired_state,
            current_state=current_state,
            service=service,
            is_mutation_needed=is_mutation_needed,
            preconditions=preconditions,
            expected_postconditions=expected_postconditions,
            input_digest=input_digest,
            expires_at=expires_at,
            data_classification="INTERNAL",
        )

    async def dispatch_actuation(
        self,
        target_state: Literal["on", "off"],
        target_entity_id: str | None = None,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch exactly one authenticated mutation request to Home Assistant.

        This is the single, auditable egress point for physical state changes.
        Retries are strictly prohibited.
        """
        if execution_id:
            if execution_id in self._dispatched_executions:
                raise AuthorizationError(
                    f"Execution '{execution_id}' has already been dispatched. Replay is strictly prohibited."
                )
            self._dispatched_executions.add(execution_id)

        test_light_id = validate_actuation_preconditions(
            target_entity_id=target_entity_id,
            operation=target_state,
        )

        desired_state = target_state.strip().lower()
        service = f"turn_{desired_state}"
        url = f"{self._base_url}/api/services/light/{service}"
        headers = self._get_headers()
        payload = {"entity_id": test_light_id}

        client = await self._get_http_client()
        try:
            resp = await client.post(url, headers=headers, json=payload, timeout=self._timeout)
            if resp.status_code == 401 or resp.status_code == 403:
                raise AuthorizationError("Home Assistant rejected actuation credentials (401/403).")
            if resp.status_code >= 400:
                raise ConnectionError(f"Home Assistant returned HTTP error on service dispatch: {resp.status_code}")

            return {
                "dispatched": True,
                "service": service,
                "entity_id": test_light_id,
                "target_state": desired_state,
                "http_status": resp.status_code,
                "dispatch_status": "accepted",
            }
        except httpx.TimeoutException:
            # Timeout during dispatch: mutation may or may not have happened.
            # Do NOT retry. Return uncertain dispatch status to be resolved via verification.
            logger.warning("Actuation dispatch timed out after %ss for %s", self._timeout, test_light_id)
            return {
                "dispatched": True,
                "service": service,
                "entity_id": test_light_id,
                "target_state": desired_state,
                "http_status": None,
                "dispatch_status": "timeout_uncertain",
            }
        except httpx.RequestError as exc:
            logger.error("Actuation dispatch failed: %s", type(exc).__name__)
            raise ConnectionError(f"Actuation dispatch failed: {type(exc).__name__}")

    async def verify_state(
        self,
        expected_state: Literal["on", "off"],
        target_entity_id: str | None = None,
        max_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> VerificationResult:
        """Independently verify reported entity state using read-only path.

        Bounded polling: stops when state matches or timeout expires.
        Zero state-changing requests are made.
        """
        test_light_id = validate_actuation_preconditions(
            target_entity_id=target_entity_id,
            operation=expected_state,
        )
        desired_state = expected_state.strip().lower()
        timeout = max_timeout if max_timeout is not None else settings.HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS
        interval = (
            poll_interval
            if poll_interval is not None
            else settings.HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS
        )

        start_time = asyncio.get_event_loop().time()
        last_state = "unknown"
        attempts = 0

        while True:
            attempts += 1
            try:
                raw = await self._readonly_client.get_state(test_light_id)
                last_state = str(raw.get("state", "unknown")).lower()
                if last_state == desired_state:
                    return VerificationResult(
                        passed=True,
                        details={
                            "entity_id": test_light_id,
                            "expected_state": desired_state,
                            "reported_state": last_state,
                            "attempts": attempts,
                            "physical_device_connectivity_claimed": False,
                        },
                    )
            except Exception as exc:
                last_state = f"read_error: {type(exc).__name__}"

            elapsed = asyncio.get_event_loop().time() - start_time
            if elapsed >= timeout:
                break

            await asyncio.sleep(min(interval, max(0.05, timeout - elapsed)))

        return VerificationResult(
            passed=False,
            reason=(
                f"State verification failed for '{test_light_id}': "
                f"expected state '{desired_state}', but reported state remained '{last_state}' after {attempts} attempts ({timeout}s)."
            ),
            details={
                "entity_id": test_light_id,
                "expected_state": desired_state,
                "reported_state": last_state,
                "attempts": attempts,
                "physical_device_connectivity_claimed": False,
            },
        )


def validate_switch_allowlist(raw_allowlist: Any = None) -> set[str]:
    """Strictly validates the Stage C switch allowlist configuration.

    Fails closed on:
    - Missing, None, or empty allowlist.
    - Non-list/set structure (e.g. dict, int, malformed JSON).
    - Wildcards ('*'), prefixes, or regex patterns.
    - Entities outside the 'switch.' domain.
    - Syntactically invalid entity IDs (must match ENTITY_ID_REGEX).
    - Empty, None, or whitespace-untrimmed entries.

    Returns a set of exact, validated switch entity IDs.
    """
    if raw_allowlist is None:
        raw_allowlist = getattr(settings, "HOME_ASSISTANT_SWITCH_ALLOWLIST", "[]")

    if isinstance(raw_allowlist, str):
        clean_str = raw_allowlist.strip()
        if not clean_str or clean_str == "[]":
            raise ValidationError("Stage C switch allowlist is empty or unconfigured (HOME_ASSISTANT_SWITCH_ALLOWLIST).")
        try:
            parsed = json.loads(clean_str)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"Malformed JSON in HOME_ASSISTANT_SWITCH_ALLOWLIST: {exc}")
        if not isinstance(parsed, (list, tuple, set)):
            raise ValidationError("HOME_ASSISTANT_SWITCH_ALLOWLIST must be a JSON array of entity ID strings.")
        items = list(parsed)
    elif isinstance(raw_allowlist, (list, tuple, set)):
        items = list(raw_allowlist)
    else:
        raise ValidationError("HOME_ASSISTANT_SWITCH_ALLOWLIST must be a list or JSON array of entity ID strings.")

    if not items:
        raise ValidationError("Stage C switch allowlist is empty. At least one allowlisted switch.* entity is required.")

    validated: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise ValidationError(f"Allowlist entries must be strings; received {type(item).__name__}: {item!r}")

        # Exact string: reject unnormalized leading/trailing whitespace
        if item != item.strip():
            raise ValidationError(f"Whitespace variations in allowlist entry '{item}' are prohibited.")

        clean_item = item.strip()
        if not clean_item:
            raise ValidationError("Empty entity ID string in HOME_ASSISTANT_SWITCH_ALLOWLIST.")

        # Reject wildcards, prefixes, traversal
        if "*" in clean_item or "?" in clean_item or "/" in clean_item or "\\" in clean_item:
            raise ValidationError(f"Wildcards or special characters in entity ID '{clean_item}' are strictly prohibited.")

        if not clean_item.startswith("switch."):
            domain = clean_item.split(".", 1)[0]
            raise ValidationError(
                f"Configured entity '{clean_item}' is in domain '{domain}'. "
                f"Only the 'switch' domain is permitted for Stage C actuation."
            )

        if not ENTITY_ID_REGEX.match(clean_item):
            raise ValidationError(f"Invalid entity ID format for allowlisted switch: '{clean_item}'.")

        validated.add(clean_item)

    return validated


def validate_switch_actuation_preconditions(
    target_entity_id: str,
    operation: str | None = None,
) -> str:
    """Validate all preconditions required before any Stage C switch actuation may occur.

    Returns the validated target switch entity ID.
    Raises AuthorizationError or ValidationError if any invariant fails.
    """
    # 0. Mandatory physical actuation server-side configuration gate
    validate_approval_secret_configuration()

    # 1. Integration must be enabled
    if not settings.HOME_ASSISTANT_ENABLED:
        raise AuthorizationError("Home Assistant integration is disabled by configuration (HOME_ASSISTANT_ENABLED=false).")

    # 2. Access token must be configured
    if not settings.HOME_ASSISTANT_ACCESS_TOKEN or not settings.HOME_ASSISTANT_ACCESS_TOKEN.strip():
        raise AuthorizationError("Home Assistant access token is missing or empty.")

    # 3. Overall physical actuation must be explicitly enabled
    if not settings.HOME_ASSISTANT_ACTUATION_ENABLED:
        raise AuthorizationError(
            "Physical actuation is disabled by default. Set HOME_ASSISTANT_ACTUATION_ENABLED=true to enable."
        )

    # 4. Stage C switch actuation must be explicitly enabled
    if not getattr(settings, "HOME_ASSISTANT_SWITCH_ACTUATION_ENABLED", False):
        raise AuthorizationError(
            "Stage C switch actuation is disabled by default. Set HOME_ASSISTANT_SWITCH_ACTUATION_ENABLED=true to enable."
        )

    # 5. Allowlist must be valid and non-empty
    allowlist = validate_switch_allowlist()

    # 6. Target entity ID must be provided and exact
    if not target_entity_id or not isinstance(target_entity_id, str):
        raise ValidationError("Target entity ID must be a non-empty string.")

    if target_entity_id != target_entity_id.strip():
        raise ValidationError(f"Target entity ID '{target_entity_id}' contains leading or trailing whitespace.")

    clean_target = target_entity_id.strip()

    if not clean_target.startswith("switch."):
        domain = clean_target.split(".", 1)[0]
        raise ValidationError(
            f"Target entity '{clean_target}' is in domain '{domain}'. "
            f"Only the 'switch' domain is permitted for Stage C actuation."
        )

    if not ENTITY_ID_REGEX.match(clean_target):
        raise ValidationError(f"Invalid entity ID format for target switch: '{clean_target}'.")

    if clean_target not in allowlist:
        raise ValidationError(
            f"Target entity '{clean_target}' is not in the Stage C allowlist ({sorted(list(allowlist))}). "
            f"Actuation of arbitrary, model-chosen, or unconfigured entities is strictly prohibited."
        )

    # 7. If operation or target state provided, validate it
    if operation is not None:
        op = str(operation).strip().lower()
        if op == "toggle":
            raise ValidationError(
                "Operation 'toggle' is prohibited in Stage C due to concurrency ambiguity. "
                "Use explicit 'on' or 'off' (turn_on or turn_off)."
            )
        if op not in ALLOWED_SERVICES and op not in ALLOWED_TARGET_STATES:
            raise ValidationError(
                f"Unsupported operation '{operation}'. Only explicit 'on' (turn_on) and 'off' (turn_off) are permitted."
            )

    return clean_target


class HomeAssistantSwitchActuationService:
    """Dedicated, narrowly scoped service for actuating explicitly allowlisted Stage C Home Assistant switches.

    Enforces:
    1. Only explicitly allowlisted switch.* entities can be targeted.
    2. Only explicit 'turn_on' and 'turn_off' operations are permitted.
    3. Stage A read-only WebSocket boundary is preserved (never used for writes).
    4. Outbound dispatch is through authenticated REST API with strict timeouts and no retries.
    5. Independent read-after-write verification confirms reported state.
    """

    def __init__(
        self,
        readonly_client: HomeAssistantClient | None = None,
        http_client: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        access_token: str | None = None,
    ) -> None:
        self._readonly_client = readonly_client or HomeAssistantClient(
            base_url=base_url,
            access_token=access_token,
        )
        self._http_client = http_client
        self._base_url = self._readonly_client._base_url
        self._access_token = access_token if access_token is not None else settings.HOME_ASSISTANT_ACCESS_TOKEN
        self._timeout = settings.HOME_ASSISTANT_ACTUATION_TIMEOUT_SECONDS
        self._dispatched_executions: set[str] = set()

    def _get_headers(self) -> dict[str, str]:
        if not self._access_token or not self._access_token.strip():
            raise AuthorizationError("Missing Home Assistant access token for actuation.")
        return {
            "Authorization": f"Bearer {self._access_token.strip()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client:
            return self._http_client
        return httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)

    async def create_plan(
        self,
        target_entity_id: str,
        target_state: Literal["on", "off"],
    ) -> SwitchActuationPlan:
        """Create a structured action plan without causing any physical action.

        Inspects the current reported state of the switch via read-only path.
        """
        valid_entity_id = validate_switch_actuation_preconditions(
            target_entity_id=target_entity_id,
            operation=target_state,
        )

        desired_state = target_state.strip().lower()
        service = f"turn_{desired_state}"

        try:
            raw_state = await self._readonly_client.get_state(valid_entity_id)
            raw_state_str = str(raw_state.get("state", "")).strip().lower()
            if not raw_state_str or raw_state_str == "unknown":
                current_state = "unknown"
                state_readiness = "state_unknown"
                is_mutation_needed = False
            elif raw_state_str in ("unavailable", "unreachable"):
                current_state = raw_state_str
                state_readiness = "state_unavailable"
                is_mutation_needed = False
            elif raw_state_str not in ("on", "off"):
                current_state = raw_state_str
                state_readiness = "state_unknown"
                is_mutation_needed = False
            elif raw_state_str == desired_state:
                current_state = raw_state_str
                state_readiness = "already_satisfied"
                is_mutation_needed = False
            else:
                current_state = raw_state_str
                state_readiness = "ready"
                is_mutation_needed = True
        except Exception as exc:
            current_state = "unavailable"
            state_readiness = "state_unavailable"
            is_mutation_needed = False
            logger.warning("Could not read current state of switch '%s': %s", valid_entity_id, exc)

        if state_readiness == "ready":
            preconditions = [
                f"Configured switch '{valid_entity_id}' is allowlisted and reachable",
                f"Current state is confirmed '{current_state}' ({state_readiness})",
                "Home Assistant Stage C switch actuation is explicitly enabled",
                "Human operator approval is granted",
            ]
        elif state_readiness == "already_satisfied":
            preconditions = [
                f"Configured switch '{valid_entity_id}' is allowlisted and reachable",
                f"Current state is already confirmed '{desired_state}'",
                "No physical mutation is required",
            ]
        elif state_readiness == "state_unavailable":
            preconditions = [
                f"Configured switch '{valid_entity_id}' is allowlisted",
                "Current state could not be read from Home Assistant (status: state_unavailable)",
                "Physical dispatch will be blocked until state can be read",
            ]
        else:
            preconditions = [
                f"Configured switch '{valid_entity_id}' is allowlisted",
                f"Current reported state is '{current_state}' (status: state_unknown, cannot be interpreted as on/off)",
                "Physical dispatch will be blocked until reliable on/off state is reported",
            ]

        expected_postconditions = [
            f"Reported state of '{valid_entity_id}' equals '{desired_state}'",
            "State verified via independent read-only read-back",
        ]

        canonical_dict = {
            "capability_id": "homeassistant.allowlisted_switch_actuate",
            "entity_id": valid_entity_id,
            "target_state": desired_state,
            "service": service,
        }
        canonical_json = json.dumps(canonical_dict, sort_keys=True, separators=(",", ":"))
        input_digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(minutes=5)).isoformat()
        plan_id = f"plan_{hashlib.sha256((valid_entity_id + desired_state + now.isoformat()).encode('utf-8')).hexdigest()[:16]}"

        return SwitchActuationPlan(
            plan_id=plan_id,
            entity_id=valid_entity_id,
            requested_state=desired_state,
            current_state=current_state,
            service=service,
            state_readiness=state_readiness,
            is_mutation_needed=is_mutation_needed,
            preconditions=preconditions,
            expected_postconditions=expected_postconditions,
            input_digest=input_digest,
            expires_at=expires_at,
            data_classification="INTERNAL",
        )

    async def dispatch_actuation(
        self,
        target_entity_id: str,
        target_state: Literal["on", "off"],
        execution_id: str | None = None,
        skip_if_already_in_state: bool = True,
    ) -> dict[str, Any]:
        """Dispatch exactly one authenticated mutation request to Home Assistant.

        This is the single, auditable egress point for Stage C physical state changes.
        Retries are strictly prohibited.
        """
        if execution_id:
            if execution_id in self._dispatched_executions:
                raise AuthorizationError(
                    f"Execution '{execution_id}' has already been dispatched. Replay is strictly prohibited."
                )
            self._dispatched_executions.add(execution_id)

        valid_entity_id = validate_switch_actuation_preconditions(
            target_entity_id=target_entity_id,
            operation=target_state,
        )

        desired_state = target_state.strip().lower()
        service = f"turn_{desired_state}"

        # Pre-dispatch authoritative state inspection
        try:
            raw_state = await self._readonly_client.get_state(valid_entity_id)
            reported_raw = str(raw_state.get("state", "")).strip().lower()
        except EntityNotFoundError as exc:
            logger.warning("Pre-dispatch check: entity '%s' not found: %s", valid_entity_id, exc)
            return {
                "dispatched": False,
                "service": service,
                "entity_id": valid_entity_id,
                "target_state": desired_state,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": f"Target entity '{valid_entity_id}' not found in Home Assistant (HTTP 404). Precondition failed.",
                "reported_state": "unavailable",
            }
        except Exception as exc:
            logger.warning("Pre-dispatch check failed for switch '%s': %s", valid_entity_id, exc)
            return {
                "dispatched": False,
                "service": service,
                "entity_id": valid_entity_id,
                "target_state": desired_state,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": f"Pre-dispatch state read failed for '{valid_entity_id}' ({type(exc).__name__}). Precondition could not be verified.",
                "reported_state": "unavailable",
            }

        # Validate reported state: must be reliably interpretable as on or off
        if not reported_raw or reported_raw in ("unknown", "unavailable", "unreachable") or reported_raw not in ("on", "off"):
            logger.warning(
                "Pre-dispatch check: switch '%s' reported state '%s', which cannot be safely interpreted as on/off.",
                valid_entity_id,
                reported_raw,
            )
            return {
                "dispatched": False,
                "service": service,
                "entity_id": valid_entity_id,
                "target_state": desired_state,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": (
                    f"Target entity '{valid_entity_id}' reported state '{reported_raw or 'empty'}'. "
                    f"Physical mutation blocked because reliable pre-actuation state could not be established."
                ),
                "reported_state": reported_raw or "unknown",
            }

        # If already in requested state, avoid unnecessary physical mutation
        if skip_if_already_in_state and reported_raw == desired_state:
            logger.info(
                "Pre-dispatch check: switch '%s' is already in desired state '%s'. Mutation skipped.",
                valid_entity_id,
                desired_state,
            )
            return {
                "dispatched": False,
                "service": service,
                "entity_id": valid_entity_id,
                "target_state": desired_state,
                "http_status": None,
                "dispatch_status": "already_satisfied",
                "reason": f"Target switch '{valid_entity_id}' is already in requested state '{desired_state}'.",
                "reported_state": desired_state,
            }

        url = f"{self._base_url}/api/services/switch/{service}"
        headers = self._get_headers()
        payload = {"entity_id": valid_entity_id}

        client = await self._get_http_client()
        try:
            resp = await client.post(url, headers=headers, json=payload, timeout=self._timeout)
            if resp.status_code == 401 or resp.status_code == 403:
                raise AuthorizationError("Home Assistant rejected actuation credentials (401/403).")
            if resp.status_code >= 400:
                raise ConnectionError(f"Home Assistant returned HTTP error on service dispatch: {resp.status_code}")

            return {
                "dispatched": True,
                "service": service,
                "entity_id": valid_entity_id,
                "target_state": desired_state,
                "http_status": resp.status_code,
                "dispatch_status": "accepted",
                "reported_state": reported_raw,
            }
        except httpx.TimeoutException:
            logger.warning("Actuation dispatch timed out after %ss for %s", self._timeout, valid_entity_id)
            return {
                "dispatched": True,
                "service": service,
                "entity_id": valid_entity_id,
                "target_state": desired_state,
                "http_status": None,
                "dispatch_status": "timeout_uncertain",
                "reported_state": reported_raw,
            }
        except httpx.RequestError as exc:
            logger.error("Actuation dispatch failed: %s", type(exc).__name__)
            raise ConnectionError(f"Actuation dispatch failed: {type(exc).__name__}")

    async def verify_state(
        self,
        target_entity_id: str,
        expected_state: Literal["on", "off"],
        max_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> VerificationResult:
        """Independently verify reported entity state using read-only path.

        Bounded polling: stops when state matches or timeout expires.
        Zero state-changing requests are made.
        """
        valid_entity_id = validate_switch_actuation_preconditions(
            target_entity_id=target_entity_id,
            operation=expected_state,
        )
        desired_state = expected_state.strip().lower()
        timeout = max_timeout if max_timeout is not None else settings.HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS
        interval = (
            poll_interval
            if poll_interval is not None
            else settings.HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS
        )

        start_time = asyncio.get_event_loop().time()
        last_state = "unknown"
        attempts = 0

        while True:
            attempts += 1
            try:
                raw = await self._readonly_client.get_state(valid_entity_id)
                last_state = str(raw.get("state", "unknown")).lower()
                if last_state == desired_state:
                    return VerificationResult(
                        passed=True,
                        details={
                            "entity_id": valid_entity_id,
                            "expected_state": desired_state,
                            "reported_state": last_state,
                            "attempts": attempts,
                            "physical_device_connectivity_claimed": False,
                        },
                    )
            except Exception as exc:
                last_state = f"read_error: {type(exc).__name__}"

            elapsed = asyncio.get_event_loop().time() - start_time
            if elapsed >= timeout:
                break

            await asyncio.sleep(min(interval, max(0.05, timeout - elapsed)))

        return VerificationResult(
            passed=False,
            reason=(
                f"State verification failed for switch '{valid_entity_id}': "
                f"expected state '{desired_state}', but reported state remained '{last_state}' after {attempts} attempts ({timeout}s)."
            ),
            details={
                "entity_id": valid_entity_id,
                "expected_state": desired_state,
                "reported_state": last_state,
                "attempts": attempts,
                "physical_device_connectivity_claimed": False,
            },
        )


def validate_climate_actuation_preconditions(
    target_entity_id: str | None = None,
    target_temperature: float | None = None,
    target_unit: str | None = None,
) -> str:
    """Validate all preconditions required before any Stage D climate actuation may occur.

    Returns the validated target climate entity ID.
    Raises AuthorizationError or ValidationError if any invariant fails.
    """
    # 0. Mandatory physical actuation server-side configuration gate
    validate_approval_secret_configuration()

    # 1. Integration must be enabled
    if not settings.HOME_ASSISTANT_ENABLED:
        raise AuthorizationError("Home Assistant integration is disabled by configuration (HOME_ASSISTANT_ENABLED=false).")

    # 2. Access token must be configured
    if not settings.HOME_ASSISTANT_ACCESS_TOKEN or not settings.HOME_ASSISTANT_ACCESS_TOKEN.strip():
        raise AuthorizationError("Home Assistant access token is missing or empty.")

    # 3. Overall physical actuation must be explicitly enabled
    if not settings.HOME_ASSISTANT_ACTUATION_ENABLED:
        raise AuthorizationError(
            "Physical actuation is disabled by default. Set HOME_ASSISTANT_ACTUATION_ENABLED=true to enable."
        )

    # 4. Climate awareness must be explicitly enabled
    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED", False):
        raise AuthorizationError(
            "Climate awareness is disabled by default. Set HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED=true to enable."
        )

    # 5. Stage D climate actuation must be explicitly enabled
    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED", False):
        raise AuthorizationError(
            "Stage D climate actuation is disabled by default. Set HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED=true to enable."
        )

    # 6. Climate allowlist must be valid and non-empty
    allowlist = validate_climate_allowlist()

    # 7. Target entity ID must be provided and exact
    if not target_entity_id or not isinstance(target_entity_id, str):
        raise ValidationError("Target entity ID must be a non-empty string.")

    if target_entity_id != target_entity_id.strip():
        raise ValidationError(f"Target entity ID '{target_entity_id}' contains leading or trailing whitespace.")

    clean_target = target_entity_id.strip()

    if any(ch in clean_target for ch in ("*", "?", "/", "\\")):
        raise ValidationError(f"Wildcards or special characters in target entity ID '{clean_target}' are prohibited.")

    if not clean_target.startswith("climate."):
        domain = clean_target.split(".", 1)[0]
        raise ValidationError(
            f"Target entity '{clean_target}' is in domain '{domain}'. "
            f"Only the 'climate' domain is permitted for Stage D climate actuation."
        )

    if not ENTITY_ID_REGEX.match(clean_target):
        raise ValidationError(f"Invalid entity ID format for target climate entity: '{clean_target}'.")

    if clean_target not in allowlist:
        raise ValidationError(
            f"Target entity '{clean_target}' is not in the Stage D climate allowlist ({sorted(list(allowlist))}). "
            f"Actuation of arbitrary, model-chosen, or unconfigured entities is strictly prohibited."
        )

    # 8. Target temperature validation
    if target_temperature is None or isinstance(target_temperature, bool) or not isinstance(target_temperature, (int, float)):
        raise ValidationError("Target temperature must be a finite numeric value.")

    f_temp = float(target_temperature)
    if not math.isfinite(f_temp):
        raise ValidationError("Non-finite target temperature is not permitted.")

    # 9. Target unit validation (if supplied)
    if target_unit is not None:
        if not isinstance(target_unit, str) or not parse_temperature_unit(target_unit):
            raise ValidationError(f"Unsupported or unrecognized temperature unit '{target_unit}'.")

    return clean_target


def validate_climate_dual_setpoint_actuation_preconditions(
    target_entity_id: str | None = None,
    target_temp_low: float | None = None,
    target_temp_high: float | None = None,
    target_unit: str | None = None,
) -> str:
    """Validate all preconditions required before any Stage D dual-setpoint climate actuation may occur.

    Returns the validated target climate entity ID.
    Raises AuthorizationError or ValidationError if any invariant fails.
    """
    # 0. Mandatory physical actuation server-side configuration gate
    validate_approval_secret_configuration()

    # 1. Integration must be enabled
    if not settings.HOME_ASSISTANT_ENABLED:
        raise AuthorizationError("Home Assistant integration is disabled by configuration (HOME_ASSISTANT_ENABLED=false).")

    # 2. Access token must be configured
    if not settings.HOME_ASSISTANT_ACCESS_TOKEN or not settings.HOME_ASSISTANT_ACCESS_TOKEN.strip():
        raise AuthorizationError("Home Assistant access token is missing or empty.")

    # 3. Overall physical actuation must be explicitly enabled
    if not settings.HOME_ASSISTANT_ACTUATION_ENABLED:
        raise AuthorizationError(
            "Physical actuation is disabled by default. Set HOME_ASSISTANT_ACTUATION_ENABLED=true to enable."
        )

    # 4. Climate awareness must be explicitly enabled
    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED", False):
        raise AuthorizationError(
            "Climate awareness is disabled by default. Set HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED=true to enable."
        )

    # 5. Stage D climate actuation must be explicitly enabled
    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED", False):
        raise AuthorizationError(
            "Stage D climate actuation is disabled by default. Set HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED=true to enable."
        )

    # 6. Stage D dual-setpoint climate actuation must be explicitly enabled
    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_DUAL_SETPOINT_ACTUATION_ENABLED", False):
        raise AuthorizationError(
            "Stage D dual-setpoint climate actuation is disabled by default. Set HOME_ASSISTANT_CLIMATE_DUAL_SETPOINT_ACTUATION_ENABLED=true to enable."
        )

    # 7. Climate allowlist must be valid and non-empty
    allowlist = validate_climate_allowlist()

    # 8. Target entity ID must be provided and exact
    if not target_entity_id or not isinstance(target_entity_id, str):
        raise ValidationError("Target entity ID must be a non-empty string.")

    if target_entity_id != target_entity_id.strip():
        raise ValidationError(f"Target entity ID '{target_entity_id}' contains leading or trailing whitespace.")

    clean_target = target_entity_id.strip()

    if any(ch in clean_target for ch in ("*", "?", "/", "\\")):
        raise ValidationError(f"Wildcards or special characters in target entity ID '{clean_target}' are prohibited.")

    if not clean_target.startswith("climate."):
        domain = clean_target.split(".", 1)[0]
        raise ValidationError(
            f"Target entity '{clean_target}' is in domain '{domain}'. "
            f"Only the 'climate' domain is permitted for Stage D climate actuation."
        )

    if not ENTITY_ID_REGEX.match(clean_target):
        raise ValidationError(f"Invalid entity ID format for target climate entity: '{clean_target}'.")

    if clean_target not in allowlist:
        raise ValidationError(
            f"Target entity '{clean_target}' is not in the Stage D climate allowlist ({sorted(list(allowlist))}). "
            f"Actuation of arbitrary, model-chosen, or unconfigured entities is strictly prohibited."
        )

    # 9. Target temperatures validation
    if target_temp_low is None or isinstance(target_temp_low, bool) or not isinstance(target_temp_low, (int, float)):
        raise ValidationError("Target lower temperature must be a finite numeric value.")

    f_low = float(target_temp_low)
    if not math.isfinite(f_low):
        raise ValidationError("Non-finite target lower temperature is not permitted.")

    if target_temp_high is None or isinstance(target_temp_high, bool) or not isinstance(target_temp_high, (int, float)):
        raise ValidationError("Target upper temperature must be a finite numeric value.")

    f_high = float(target_temp_high)
    if not math.isfinite(f_high):
        raise ValidationError("Non-finite target upper temperature is not permitted.")

    # 10. Ordered range validation
    if f_low >= f_high:
        raise ValidationError(
            f"Requested lower target temperature ({f_low}) must be strictly less than upper target temperature ({f_high})."
        )

    # 11. Target unit validation (if supplied)
    if target_unit is not None:
        if not isinstance(target_unit, str) or not parse_temperature_unit(target_unit):
            raise ValidationError(f"Unsupported or unrecognized temperature unit '{target_unit}'.")

    return clean_target


def validate_climate_mode_actuation_preconditions(
    target_entity_id: str | None = None,
    target_hvac_mode: str | None = None,
) -> tuple[str, str]:
    """Validate all preconditions required before any Stage D climate HVAC mode actuation may occur.

    Returns (validated_entity_id, validated_hvac_mode).
    Raises AuthorizationError or ValidationError if any invariant fails.
    """
    # 0. Mandatory physical actuation server-side configuration gate
    validate_approval_secret_configuration()

    # 1. Integration must be enabled
    if not settings.HOME_ASSISTANT_ENABLED:
        raise AuthorizationError(
            "Home Assistant integration is disabled by configuration (HOME_ASSISTANT_ENABLED=false)."
        )

    # 2. Access token must be configured
    if not settings.HOME_ASSISTANT_ACCESS_TOKEN or not settings.HOME_ASSISTANT_ACCESS_TOKEN.strip():
        raise AuthorizationError("Home Assistant access token is missing or empty.")

    # 3. Overall physical actuation must be explicitly enabled
    if not settings.HOME_ASSISTANT_ACTUATION_ENABLED:
        raise AuthorizationError(
            "Physical actuation is disabled by default. Set HOME_ASSISTANT_ACTUATION_ENABLED=true to enable."
        )

    # 4. Climate awareness must be explicitly enabled
    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED", False):
        raise AuthorizationError(
            "Climate awareness is disabled by default. Set HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED=true to enable."
        )

    # 5. Stage D climate actuation parent gate must be explicitly enabled
    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED", False):
        raise AuthorizationError(
            "Stage D climate actuation is disabled by default. Set HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED=true to enable."
        )

    # 6. Stage D climate mode actuation must be explicitly enabled
    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED", False):
        raise AuthorizationError(
            "Stage D climate HVAC mode actuation is disabled by default. "
            "Set HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED=true to enable."
        )

    # 7. Climate allowlist and per-entity mode allowlist must be valid and non-empty
    allowlist = validate_climate_allowlist()
    mode_allowlist = validate_climate_mode_allowlist(allowlist=allowlist)

    # 8. Target entity ID must be provided and exact
    if not target_entity_id or not isinstance(target_entity_id, str):
        raise ValidationError("Target entity ID must be a non-empty string.")

    if target_entity_id != target_entity_id.strip():
        raise ValidationError(f"Target entity ID '{target_entity_id}' contains leading or trailing whitespace.")

    clean_target = target_entity_id.strip()

    if any(ch in clean_target for ch in ("*", "?", "/", "\\")):
        raise ValidationError(f"Wildcards or special characters in target entity ID '{clean_target}' are prohibited.")

    if not clean_target.startswith("climate."):
        domain = clean_target.split(".", 1)[0]
        raise ValidationError(
            f"Target entity '{clean_target}' is in domain '{domain}'. "
            f"Only the 'climate' domain is permitted for Stage D climate actuation."
        )

    if not ENTITY_ID_REGEX.match(clean_target):
        raise ValidationError(f"Invalid entity ID format for target climate entity: '{clean_target}'.")

    if clean_target not in allowlist:
        raise ValidationError(
            f"Target entity '{clean_target}' is not in the Stage D climate allowlist ({sorted(list(allowlist))}). "
            f"Actuation of arbitrary, model-chosen, or unconfigured entities is strictly prohibited."
        )

    if clean_target not in mode_allowlist:
        raise ValidationError(
            f"Target entity '{clean_target}' is not in HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST."
        )

    # 9. Target HVAC mode validation and server-side mode allowlist check
    clean_mode = validate_hvac_mode_value(target_hvac_mode, field_name="target_hvac_mode")
    permitted_modes = mode_allowlist[clean_target]
    if clean_mode not in permitted_modes:
        raise ValidationError(
            f"Requested HVAC mode '{clean_mode}' is not permitted for '{clean_target}' "
            f"in HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST ({permitted_modes})."
        )

    return clean_target, clean_mode


def validate_climate_fan_mode_actuation_preconditions(
    target_entity_id: str | None = None,
    target_fan_mode: str | None = None,
) -> tuple[str, str]:
    """Validate all preconditions required before any Stage D climate fan-mode actuation may occur.

    Returns (validated_entity_id, validated_fan_mode).
    Raises AuthorizationError or ValidationError if any invariant fails.
    """
    validate_approval_secret_configuration()

    if not settings.HOME_ASSISTANT_ENABLED:
        raise AuthorizationError(
            "Home Assistant integration is disabled by configuration (HOME_ASSISTANT_ENABLED=false)."
        )

    if not settings.HOME_ASSISTANT_ACCESS_TOKEN or not settings.HOME_ASSISTANT_ACCESS_TOKEN.strip():
        raise AuthorizationError("Home Assistant access token is missing or empty.")

    if not settings.HOME_ASSISTANT_ACTUATION_ENABLED:
        raise AuthorizationError(
            "Physical actuation is disabled by default. Set HOME_ASSISTANT_ACTUATION_ENABLED=true to enable."
        )

    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED", False):
        raise AuthorizationError(
            "Climate awareness is disabled by default. Set HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED=true to enable."
        )

    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED", False):
        raise AuthorizationError(
            "Stage D climate actuation is disabled by default. Set HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED=true to enable."
        )

    if not getattr(settings, "HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED", False):
        raise AuthorizationError(
            "Stage D climate fan-mode actuation is disabled by default. "
            "Set HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED=true to enable."
        )

    allowlist = validate_climate_allowlist()
    fan_mode_allowlist = validate_climate_fan_mode_allowlist(allowlist=allowlist)

    if not target_entity_id or not isinstance(target_entity_id, str):
        raise ValidationError("Target entity ID must be a non-empty string.")

    if target_entity_id != target_entity_id.strip():
        raise ValidationError(f"Target entity ID '{target_entity_id}' contains leading or trailing whitespace.")

    clean_target = target_entity_id.strip()

    if any(ch in clean_target for ch in ("*", "?", "/", "\\")):
        raise ValidationError(f"Wildcards or special characters in target entity ID '{clean_target}' are prohibited.")

    if not clean_target.startswith("climate."):
        domain = clean_target.split(".", 1)[0]
        raise ValidationError(
            f"Target entity '{clean_target}' is in domain '{domain}'. "
            "Only the 'climate' domain is permitted for Stage D climate actuation."
        )

    if not ENTITY_ID_REGEX.match(clean_target):
        raise ValidationError(f"Invalid entity ID format for target climate entity: '{clean_target}'.")

    if clean_target not in allowlist:
        raise ValidationError(
            f"Target entity '{clean_target}' is not in the Stage D climate allowlist ({sorted(list(allowlist))})."
        )

    if clean_target not in fan_mode_allowlist:
        raise ValidationError(
            f"Target entity '{clean_target}' is not in HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST."
        )

    clean_mode = validate_fan_mode_value(
        target_fan_mode, field_name="target_fan_mode", reject_sentinels=True
    )
    HomeAssistantClient._validate_and_sanitize_url(
        settings.HOME_ASSISTANT_BASE_URL,
        allow_insecure_transport=settings.HOME_ASSISTANT_ALLOW_INSECURE_TRANSPORT,
    )
    permitted_modes = fan_mode_allowlist[clean_target]
    if clean_mode not in permitted_modes:
        raise ValidationError(
            f"Requested fan mode '{clean_mode}' is not permitted for '{clean_target}' "
            f"in HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST ({permitted_modes})."
        )

    return clean_target, clean_mode


class HomeAssistantClimateActuationService:
    """Dedicated, narrowly scoped service for actuating explicitly allowlisted Stage D Home Assistant climate entities.

    Enforces:
    1. Only explicitly allowlisted climate.* entities can be targeted.
    2. Only the single 'climate.set_temperature' operation is permitted.
    3. Entity must be in a verified compatible operating mode (heat or cool).
    4. Decimal-safe step alignment against trusted server-side grid origin.
    5. Stage A read-only WebSocket boundary is preserved (never used for writes).
    6. Outbound dispatch is through authenticated REST API with strict timeouts and no retries.
    7. Independent read-after-write verification confirms reported target temperature.
    """

    def __init__(
        self,
        readonly_client: HomeAssistantClient | None = None,
        http_client: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        access_token: str | None = None,
        climate_service: HomeAssistantClimateService | None = None,
    ) -> None:
        self._readonly_client = readonly_client or HomeAssistantClient(
            base_url=base_url,
            access_token=access_token,
        )
        self._http_client = http_client
        self._base_url = self._readonly_client._base_url
        self._access_token = access_token if access_token is not None else settings.HOME_ASSISTANT_ACCESS_TOKEN
        self._timeout = settings.HOME_ASSISTANT_ACTUATION_TIMEOUT_SECONDS
        self._dispatched_executions: set[str] = set()
        self._climate_service = climate_service or HomeAssistantClimateService(
            readonly_client=self._readonly_client,
        )

    def _get_headers(self) -> dict[str, str]:
        if not self._access_token or not self._access_token.strip():
            raise AuthorizationError("Missing Home Assistant access token for actuation.")
        return {
            "Authorization": f"Bearer {self._access_token.strip()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client:
            return self._http_client
        return httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)

    async def create_plan(
        self,
        target_entity_id: str,
        target_temperature: float,
        target_unit: str | None = None,
    ) -> ClimateActuationPlan:
        """Create a structured climate actuation plan without causing any physical action.

        Inspects the current reported state and operating bounds of the climate entity via read-only feasibility assessment.
        """
        valid_entity_id = validate_climate_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_temperature=target_temperature,
            target_unit=target_unit,
        )

        # Assess setpoint feasibility using authoritative read-only climate planner
        feasibility = await self._climate_service.assess_setpoint_feasibility(
            target_entity_id=valid_entity_id,
            requested_temperature=target_temperature,
            requested_unit=target_unit,
        )

        current_target = feasibility.target_temperature
        is_already_satisfied = (
            current_target is not None
            and abs(float(current_target) - float(target_temperature)) < 1e-6
        )

        if not feasibility.is_feasible or feasibility.feasibility_status != "ready":
            state_readiness = feasibility.feasibility_status
            is_mutation_needed = False
        elif is_already_satisfied:
            state_readiness = "already_satisfied"
            is_mutation_needed = False
        else:
            state_readiness = "ready"
            is_mutation_needed = True

        unit_str = f" {target_unit}" if target_unit else ""
        if state_readiness == "ready":
            preconditions = [
                f"Configured climate entity '{valid_entity_id}' is allowlisted and reachable",
                f"Active operating mode is '{feasibility.hvac_mode}' (single-setpoint compatible)",
                f"Target temperature {target_temperature}{unit_str} is within operating bounds and aligns with trusted grid origin",
                "Home Assistant Stage D climate actuation is explicitly enabled",
                "Human operator approval is granted",
            ]
        elif state_readiness == "already_satisfied":
            preconditions = [
                f"Configured climate entity '{valid_entity_id}' is allowlisted and reachable",
                f"Current target temperature is already confirmed {target_temperature}{unit_str}",
                "No physical mutation is required",
            ]
        else:
            preconditions = [
                f"Configured climate entity '{valid_entity_id}' is allowlisted",
                f"Feasibility status is '{state_readiness}' ({'; '.join(feasibility.reasons)})",
                "Physical dispatch will be blocked until operating preconditions are satisfied",
            ]

        expected_postconditions = [
            f"Reported target temperature of '{valid_entity_id}' equals {target_temperature}{unit_str}",
            "Target temperature verified via independent read-only read-back",
        ]

        canonical_dict = {
            "capability_id": "homeassistant.allowlisted_climate_setpoint_actuate",
            "entity_id": valid_entity_id,
            "service": "climate.set_temperature",
            "target_temperature": float(target_temperature),
            "target_unit": target_unit,
        }
        canonical_json = json.dumps(canonical_dict, sort_keys=True, separators=(",", ":"))
        input_digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(minutes=5)).isoformat()
        plan_id = f"plan_climate_act_{hashlib.sha256((valid_entity_id + str(target_temperature) + now.isoformat()).encode('utf-8')).hexdigest()[:16]}"

        return ClimateActuationPlan(
            plan_id=plan_id,
            entity_id=valid_entity_id,
            requested_temperature=target_temperature,
            requested_unit=target_unit,
            current_temperature=feasibility.current_temperature,
            current_target_temperature=current_target,
            hvac_mode=feasibility.hvac_mode,
            service="climate.set_temperature",
            state_readiness=state_readiness,
            is_mutation_needed=is_mutation_needed,
            preconditions=preconditions,
            expected_postconditions=expected_postconditions,
            input_digest=input_digest,
            expires_at=expires_at,
            data_classification="INTERNAL",
            is_mutation_performed=False,
        )

    async def dispatch_actuation(
        self,
        target_entity_id: str,
        target_temperature: float,
        target_unit: str | None = None,
        execution_id: str | None = None,
        skip_if_already_in_state: bool = True,
    ) -> dict[str, Any]:
        """Dispatch exactly one authenticated mutation request to Home Assistant set_temperature.

        This is the single, auditable egress point for Stage D climate setpoint state changes.
        Retries are strictly prohibited.
        """
        if execution_id:
            if execution_id in self._dispatched_executions:
                raise AuthorizationError(
                    f"Execution '{execution_id}' has already been dispatched. Replay is strictly prohibited."
                )

        valid_entity_id = validate_climate_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_temperature=target_temperature,
            target_unit=target_unit,
        )

        # Fresh pre-dispatch authoritative feasibility inspection
        try:
            plan = await self._climate_service.assess_setpoint_feasibility(
                target_entity_id=valid_entity_id,
                requested_temperature=target_temperature,
                requested_unit=target_unit,
            )
        except Exception as exc:
            logger.warning("Pre-dispatch check failed for climate entity '%s': %s", valid_entity_id, exc)
            return {
                "dispatched": False,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temperature": float(target_temperature),
                "target_unit": target_unit,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": f"Pre-dispatch feasibility assessment failed for '{valid_entity_id}' ({type(exc).__name__}): {exc}",
                "reported_temperature": None,
                "reported_mode": "unavailable",
            }

        if not plan.is_feasible or plan.feasibility_status != "ready":
            reason_str = "; ".join(plan.reasons) if plan.reasons else f"Status: {plan.feasibility_status}"
            logger.warning(
                "Pre-dispatch check: climate entity '%s' feasibility check failed: %s",
                valid_entity_id,
                reason_str,
            )
            return {
                "dispatched": False,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temperature": float(target_temperature),
                "target_unit": target_unit,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": f"Pre-dispatch feasibility check failed with status '{plan.feasibility_status}': {reason_str}",
                "reported_temperature": plan.target_temperature,
                "reported_mode": plan.hvac_mode or "unknown",
            }

        # If already set to requested target temperature, avoid redundant physical mutation
        if (
            skip_if_already_in_state
            and plan.target_temperature is not None
            and abs(float(plan.target_temperature) - float(target_temperature)) < 1e-6
        ):
            logger.info(
                "Pre-dispatch check: climate entity '%s' is already at requested target temperature %s. Mutation skipped.",
                valid_entity_id,
                target_temperature,
            )
            return {
                "dispatched": False,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temperature": float(target_temperature),
                "target_unit": target_unit,
                "http_status": None,
                "dispatch_status": "already_satisfied",
                "reason": f"Target climate entity '{valid_entity_id}' is already set to requested target temperature {target_temperature}.",
                "reported_temperature": plan.target_temperature,
                "reported_mode": plan.hvac_mode,
            }

        if execution_id:
            self._dispatched_executions.add(execution_id)

        url = f"{self._base_url}/api/services/climate/set_temperature"
        headers = self._get_headers()
        payload = {
            "entity_id": valid_entity_id,
            "temperature": float(target_temperature),
        }

        client = await self._get_http_client()
        try:
            resp = await client.post(url, headers=headers, json=payload, timeout=self._timeout)
            if resp.status_code in (401, 403):
                raise AuthorizationError("Home Assistant rejected climate actuation credentials (401/403).")
            if resp.status_code >= 400:
                raise ConnectionError(f"Home Assistant returned HTTP error on service dispatch: {resp.status_code}")

            return {
                "dispatched": True,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temperature": float(target_temperature),
                "target_unit": target_unit,
                "http_status": resp.status_code,
                "dispatch_status": "accepted",
                "reported_temperature": plan.target_temperature,
                "reported_mode": plan.hvac_mode,
            }
        except httpx.TimeoutException:
            logger.warning("Climate actuation dispatch timed out after %ss for %s", self._timeout, valid_entity_id)
            return {
                "dispatched": True,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temperature": float(target_temperature),
                "target_unit": target_unit,
                "http_status": None,
                "dispatch_status": "timeout_uncertain",
                "reported_temperature": plan.target_temperature,
                "reported_mode": plan.hvac_mode,
            }
        except httpx.RequestError as exc:
            logger.error("Climate actuation dispatch failed: %s", type(exc).__name__)
            raise ConnectionError(f"Climate actuation dispatch failed: {type(exc).__name__}")

    async def verify_state(
        self,
        target_entity_id: str,
        expected_temperature: float,
        target_unit: str | None = None,
        max_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> VerificationResult:
        """Independently verify reported entity target temperature using read-only path.

        Bounded polling: stops when target temperature matches or timeout expires.
        Zero state-changing requests are made.
        """
        valid_entity_id = validate_climate_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_temperature=expected_temperature,
            target_unit=target_unit,
        )
        timeout = max_timeout if max_timeout is not None else settings.HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS
        interval = (
            poll_interval
            if poll_interval is not None
            else settings.HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS
        )

        start_time = asyncio.get_event_loop().time()
        last_temp: Any = "unknown"
        attempts = 0

        while True:
            attempts += 1
            try:
                raw = await self._readonly_client.get_state(valid_entity_id)
                attrs = raw.get("attributes", {}) if isinstance(raw, dict) else {}
                raw_target = attrs.get("temperature")
                if raw_target is not None and not isinstance(raw_target, bool):
                    try:
                        f_raw = float(raw_target)
                        last_temp = f_raw
                        if math.isfinite(f_raw) and abs(f_raw - float(expected_temperature)) < 1e-6:
                            return VerificationResult(
                                passed=True,
                                details={
                                    "entity_id": valid_entity_id,
                                    "expected_temperature": float(expected_temperature),
                                    "reported_temperature": f_raw,
                                    "reported_mode": raw.get("state"),
                                    "attempts": attempts,
                                    "physical_device_connectivity_claimed": False,
                                },
                            )
                    except (ValueError, TypeError):
                        last_temp = f"invalid_numeric: {raw_target!r}"
                else:
                    last_temp = "none"
            except Exception as exc:
                last_temp = f"read_error: {type(exc).__name__}"

            elapsed = asyncio.get_event_loop().time() - start_time
            if elapsed >= timeout:
                break

            await asyncio.sleep(min(interval, max(0.05, timeout - elapsed)))

        return VerificationResult(
            passed=False,
            reason=(
                f"State verification failed for climate entity '{valid_entity_id}': "
                f"expected target temperature {expected_temperature}, but reported target temperature remained '{last_temp}' after {attempts} attempts ({timeout}s)."
            ),
            details={
                "entity_id": valid_entity_id,
                "expected_temperature": float(expected_temperature),
                "reported_temperature": last_temp,
                "attempts": attempts,
                "physical_device_connectivity_claimed": False,
            },
        )

    async def create_dual_setpoint_plan(
        self,
        target_entity_id: str,
        target_temp_low: float,
        target_temp_high: float,
        target_unit: str | None = None,
    ) -> ClimateDualSetpointActuationPlan:
        """Create a structured dual-setpoint climate actuation plan without causing any physical action.

        Inspects the current reported state and operating bounds of the climate entity via read-only dual-setpoint feasibility assessment.
        """
        valid_entity_id = validate_climate_dual_setpoint_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_temp_low=target_temp_low,
            target_temp_high=target_temp_high,
            target_unit=target_unit,
        )

        # Assess dual-setpoint feasibility using authoritative read-only climate planner
        feasibility = await self._climate_service.assess_dual_setpoint_feasibility(
            target_entity_id=valid_entity_id,
            target_temp_low=target_temp_low,
            target_temp_high=target_temp_high,
            requested_unit=target_unit,
        )

        curr_low = feasibility.current_target_temp_low
        curr_high = feasibility.current_target_temp_high
        is_already_satisfied = (
            curr_low is not None
            and curr_high is not None
            and abs(float(curr_low) - float(target_temp_low)) < 1e-6
            and abs(float(curr_high) - float(target_temp_high)) < 1e-6
        )

        if not feasibility.is_feasible or feasibility.feasibility_status != "ready":
            state_readiness = feasibility.feasibility_status
            is_mutation_needed = False
        elif is_already_satisfied:
            state_readiness = "already_satisfied"
            is_mutation_needed = False
        else:
            state_readiness = "ready"
            is_mutation_needed = True

        unit_str = f" {target_unit}" if target_unit else ""
        if state_readiness == "ready":
            preconditions = [
                f"Configured climate entity '{valid_entity_id}' is allowlisted and reachable",
                f"Active operating mode is '{feasibility.hvac_mode}' (dual-setpoint heat_cool)",
                f"Target range [{target_temp_low}, {target_temp_high}]{unit_str} is within operating bounds and aligns with trusted grid origin",
                "Home Assistant Stage D dual-setpoint climate actuation is explicitly enabled",
                "Human operator approval is granted",
            ]
        elif state_readiness == "already_satisfied":
            preconditions = [
                f"Configured climate entity '{valid_entity_id}' is allowlisted and reachable",
                f"Current target range is already confirmed [{target_temp_low}, {target_temp_high}]{unit_str}",
                "No physical mutation is required",
            ]
        else:
            preconditions = [
                f"Configured climate entity '{valid_entity_id}' is allowlisted",
                f"Feasibility status is '{state_readiness}' ({'; '.join(feasibility.reasons)})",
                "Physical dispatch will be blocked until operating preconditions are satisfied",
            ]

        expected_postconditions = [
            f"Reported target_temp_low of '{valid_entity_id}' equals {target_temp_low}{unit_str}",
            f"Reported target_temp_high of '{valid_entity_id}' equals {target_temp_high}{unit_str}",
            "Target temperature range verified via independent read-only read-back",
        ]

        canonical_dict = {
            "capability_id": "homeassistant.allowlisted_climate_dual_setpoint_actuate",
            "entity_id": valid_entity_id,
            "service": "climate.set_temperature",
            "target_temp_low": float(target_temp_low),
            "target_temp_high": float(target_temp_high),
            "target_unit": target_unit,
        }
        canonical_json = json.dumps(canonical_dict, sort_keys=True, separators=(",", ":"))
        input_digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(minutes=5)).isoformat()
        plan_id = f"plan_climate_dual_act_{hashlib.sha256((valid_entity_id + str(target_temp_low) + str(target_temp_high) + now.isoformat()).encode('utf-8')).hexdigest()[:16]}"

        return ClimateDualSetpointActuationPlan(
            plan_id=plan_id,
            entity_id=valid_entity_id,
            requested_temp_low=target_temp_low,
            requested_temp_high=target_temp_high,
            requested_unit=target_unit,
            current_temperature=feasibility.current_temperature,
            current_target_temp_low=curr_low,
            current_target_temp_high=curr_high,
            hvac_mode=feasibility.hvac_mode,
            service="climate.set_temperature",
            state_readiness=state_readiness,
            is_mutation_needed=is_mutation_needed,
            preconditions=preconditions,
            expected_postconditions=expected_postconditions,
            input_digest=input_digest,
            expires_at=expires_at,
            data_classification="INTERNAL",
            is_mutation_performed=False,
        )

    async def dispatch_dual_setpoint_actuation(
        self,
        target_entity_id: str,
        target_temp_low: float,
        target_temp_high: float,
        target_unit: str | None = None,
        execution_id: str | None = None,
        skip_if_already_in_state: bool = True,
    ) -> dict[str, Any]:
        """Dispatch exactly one authenticated mutation request to Home Assistant set_temperature for dual setpoints.

        This is the single, auditable egress point for Stage D dual-setpoint climate state changes.
        Retries are strictly prohibited.
        """
        if execution_id:
            if execution_id in self._dispatched_executions:
                raise AuthorizationError(
                    f"Execution '{execution_id}' has already been dispatched. Replay is strictly prohibited."
                )

        valid_entity_id = validate_climate_dual_setpoint_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_temp_low=target_temp_low,
            target_temp_high=target_temp_high,
            target_unit=target_unit,
        )

        # Fresh pre-dispatch authoritative feasibility inspection
        try:
            plan = await self._climate_service.assess_dual_setpoint_feasibility(
                target_entity_id=valid_entity_id,
                target_temp_low=target_temp_low,
                target_temp_high=target_temp_high,
                requested_unit=target_unit,
            )
        except Exception as exc:
            logger.warning("Pre-dispatch check failed for dual-setpoint climate entity '%s': %s", valid_entity_id, exc)
            return {
                "dispatched": False,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temp_low": float(target_temp_low),
                "target_temp_high": float(target_temp_high),
                "target_unit": target_unit,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": f"Pre-dispatch feasibility assessment failed for '{valid_entity_id}' ({type(exc).__name__}): {exc}",
                "reported_temp_low": None,
                "reported_temp_high": None,
                "reported_mode": "unavailable",
            }

        if not plan.is_feasible or plan.feasibility_status != "ready":
            reason_str = "; ".join(plan.reasons) if plan.reasons else f"Status: {plan.feasibility_status}"
            logger.warning(
                "Pre-dispatch check: climate entity '%s' dual-setpoint feasibility check failed: %s",
                valid_entity_id,
                reason_str,
            )
            return {
                "dispatched": False,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temp_low": float(target_temp_low),
                "target_temp_high": float(target_temp_high),
                "target_unit": target_unit,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": f"Pre-dispatch feasibility check failed with status '{plan.feasibility_status}': {reason_str}",
                "reported_temp_low": plan.current_target_temp_low,
                "reported_temp_high": plan.current_target_temp_high,
                "reported_mode": plan.hvac_mode or "unknown",
            }

        # If already set to requested target range, avoid redundant physical mutation
        if (
            skip_if_already_in_state
            and plan.current_target_temp_low is not None
            and plan.current_target_temp_high is not None
            and abs(float(plan.current_target_temp_low) - float(target_temp_low)) < 1e-6
            and abs(float(plan.current_target_temp_high) - float(target_temp_high)) < 1e-6
        ):
            logger.info(
                "Pre-dispatch check: climate entity '%s' is already at requested target range [%s, %s]. Mutation skipped.",
                valid_entity_id,
                target_temp_low,
                target_temp_high,
            )
            return {
                "dispatched": False,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temp_low": float(target_temp_low),
                "target_temp_high": float(target_temp_high),
                "target_unit": target_unit,
                "http_status": None,
                "dispatch_status": "already_satisfied",
                "reason": f"Target climate entity '{valid_entity_id}' is already set to requested target range [{target_temp_low}, {target_temp_high}].",
                "reported_temp_low": plan.current_target_temp_low,
                "reported_temp_high": plan.current_target_temp_high,
                "reported_mode": plan.hvac_mode,
            }

        if execution_id:
            self._dispatched_executions.add(execution_id)

        url = f"{self._base_url}/api/services/climate/set_temperature"
        headers = self._get_headers()
        payload = {
            "entity_id": valid_entity_id,
            "target_temp_low": float(target_temp_low),
            "target_temp_high": float(target_temp_high),
        }

        client = await self._get_http_client()
        try:
            resp = await client.post(url, headers=headers, json=payload, timeout=self._timeout)
            if resp.status_code in (401, 403):
                raise AuthorizationError("Home Assistant rejected climate actuation credentials (401/403).")
            if resp.status_code >= 400:
                raise ConnectionError(f"Home Assistant returned HTTP error on service dispatch: {resp.status_code}")

            return {
                "dispatched": True,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temp_low": float(target_temp_low),
                "target_temp_high": float(target_temp_high),
                "target_unit": target_unit,
                "http_status": resp.status_code,
                "dispatch_status": "accepted",
                "reported_temp_low": plan.current_target_temp_low,
                "reported_temp_high": plan.current_target_temp_high,
                "reported_mode": plan.hvac_mode,
            }
        except httpx.TimeoutException:
            logger.warning("Climate dual-setpoint actuation dispatch timed out after %ss for %s", self._timeout, valid_entity_id)
            return {
                "dispatched": True,
                "service": "climate.set_temperature",
                "entity_id": valid_entity_id,
                "target_temp_low": float(target_temp_low),
                "target_temp_high": float(target_temp_high),
                "target_unit": target_unit,
                "http_status": None,
                "dispatch_status": "timeout_uncertain",
                "reported_temp_low": plan.current_target_temp_low,
                "reported_temp_high": plan.current_target_temp_high,
                "reported_mode": plan.hvac_mode,
            }
        except httpx.RequestError as exc:
            logger.error("Climate dual-setpoint actuation dispatch failed: %s", type(exc).__name__)
            raise ConnectionError(f"Climate dual-setpoint actuation dispatch failed: {type(exc).__name__}")

    async def verify_dual_setpoint_state(
        self,
        target_entity_id: str,
        expected_temp_low: float,
        expected_temp_high: float,
        target_unit: str | None = None,
        max_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> VerificationResult:
        """Independently verify reported entity target temperature range using read-only path.

        Bounded polling: stops when both target_temp_low and target_temp_high match or timeout expires.
        Zero state-changing requests are made.
        """
        valid_entity_id = validate_climate_dual_setpoint_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_temp_low=expected_temp_low,
            target_temp_high=expected_temp_high,
            target_unit=target_unit,
        )
        timeout = max_timeout if max_timeout is not None else settings.HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS
        interval = (
            poll_interval
            if poll_interval is not None
            else settings.HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS
        )

        start_time = asyncio.get_event_loop().time()
        last_low: Any = "unknown"
        last_high: Any = "unknown"
        attempts = 0

        while True:
            attempts += 1
            try:
                raw = await self._readonly_client.get_state(valid_entity_id)
                attrs = raw.get("attributes", {}) if isinstance(raw, dict) else {}
                raw_low = attrs.get("target_temp_low")
                raw_high = attrs.get("target_temp_high")

                valid_nums = True
                f_low = None
                f_high = None

                if raw_low is not None and not isinstance(raw_low, bool):
                    try:
                        f_low = float(raw_low)
                        last_low = f_low
                        if not math.isfinite(f_low):
                            valid_nums = False
                    except (ValueError, TypeError):
                        valid_nums = False
                        last_low = f"invalid_numeric: {raw_low!r}"
                else:
                    valid_nums = False
                    last_low = "none"

                if raw_high is not None and not isinstance(raw_high, bool):
                    try:
                        f_high = float(raw_high)
                        last_high = f_high
                        if not math.isfinite(f_high):
                            valid_nums = False
                    except (ValueError, TypeError):
                        valid_nums = False
                        last_high = f"invalid_numeric: {raw_high!r}"
                else:
                    valid_nums = False
                    last_high = "none"

                if valid_nums and f_low is not None and f_high is not None:
                    low_match = abs(f_low - float(expected_temp_low)) < 1e-6
                    high_match = abs(f_high - float(expected_temp_high)) < 1e-6
                    if low_match and high_match:
                        return VerificationResult(
                            passed=True,
                            details={
                                "entity_id": valid_entity_id,
                                "expected_temp_low": float(expected_temp_low),
                                "expected_temp_high": float(expected_temp_high),
                                "reported_temp_low": f_low,
                                "reported_temp_high": f_high,
                                "reported_mode": raw.get("state"),
                                "attempts": attempts,
                                "physical_device_connectivity_claimed": False,
                            },
                        )
            except Exception as exc:
                last_low = f"read_error: {type(exc).__name__}"
                last_high = f"read_error: {type(exc).__name__}"

            elapsed = asyncio.get_event_loop().time() - start_time
            if elapsed >= timeout:
                break

            await asyncio.sleep(min(interval, max(0.05, timeout - elapsed)))

        return VerificationResult(
            passed=False,
            reason=(
                f"State verification failed for climate entity '{valid_entity_id}': "
                f"expected target range [{expected_temp_low}, {expected_temp_high}], but reported range remained [{last_low}, {last_high}] "
                f"after {attempts} attempts ({timeout}s)."
            ),
            details={
                "entity_id": valid_entity_id,
                "expected_temp_low": float(expected_temp_low),
                "expected_temp_high": float(expected_temp_high),
                "reported_temp_low": last_low,
                "reported_temp_high": last_high,
                "attempts": attempts,
                "physical_device_connectivity_claimed": False,
            },
        )

    async def create_mode_plan(
        self,
        target_entity_id: str,
        target_hvac_mode: str,
    ) -> ClimateModeActuationPlan:
        """Create a structured HVAC mode actuation plan without causing any physical action."""
        valid_entity_id, valid_mode = validate_climate_mode_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_hvac_mode=target_hvac_mode,
        )
        feasibility = await self._climate_service.assess_mode_feasibility(
            target_entity_id=valid_entity_id,
            target_hvac_mode=valid_mode,
        )

        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(minutes=5)).isoformat()
        plan_id = (
            f"plan_climate_mode_act_"
            f"{hashlib.sha256((valid_entity_id + valid_mode + now.isoformat()).encode('utf-8')).hexdigest()[:16]}"
        )

        return ClimateModeActuationPlan(
            plan_id=plan_id,
            entity_id=valid_entity_id,
            requested_hvac_mode=valid_mode,
            current_hvac_mode=feasibility.current_hvac_mode,
            hvac_modes=feasibility.hvac_modes,
            service="climate.set_hvac_mode",
            state_readiness=feasibility.readiness_status,
            is_mutation_needed=feasibility.is_mutation_needed,
            preconditions=feasibility.preconditions,
            expected_postconditions=feasibility.expected_postconditions,
            input_digest=feasibility.input_digest,
            expires_at=expires_at,
            data_classification=feasibility.data_classification,
            is_mutation_performed=False,
            physical_device_connectivity_claimed=False,
        )

    async def dispatch_mode_actuation(
        self,
        target_entity_id: str,
        target_hvac_mode: str,
        execution_id: str | None = None,
        expected_current_hvac_mode: str | None = None,
        expected_hvac_modes: list[str] | None = None,
        skip_if_already_in_state: bool = True,
        execution_deadline: float | None = None,
    ) -> dict[str, Any]:
        """Dispatch at most one authenticated mutation request to Home Assistant climate.set_hvac_mode.

        Retries are strictly prohibited.
        """
        if execution_id and execution_id in self._dispatched_executions:
            raise AuthorizationError(
                f"Execution '{execution_id}' has already been dispatched. Replay is strictly prohibited."
            )

        valid_entity_id, valid_mode = validate_climate_mode_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_hvac_mode=target_hvac_mode,
        )

        min_settle = 0.05
        # Fresh pre-dispatch authoritative feasibility inspection
        try:
            if execution_deadline is not None:
                remaining_preflight = execution_deadline - asyncio.get_running_loop().time()
                if remaining_preflight <= min_settle:
                    return {
                        "dispatched": False,
                        "service": "climate.set_hvac_mode",
                        "entity_id": valid_entity_id,
                        "target_hvac_mode": valid_mode,
                        "http_status": None,
                        "dispatch_status": "blocked_precondition",
                        "reason": "Insufficient remaining execution budget before preflight inspection.",
                        "reported_hvac_mode": None,
                        "hvac_modes": [],
                    }
                plan = await asyncio.wait_for(
                    self._climate_service.assess_mode_feasibility(
                        target_entity_id=valid_entity_id,
                        target_hvac_mode=valid_mode,
                    ),
                    timeout=remaining_preflight,
                )
            else:
                plan = await self._climate_service.assess_mode_feasibility(
                    target_entity_id=valid_entity_id,
                    target_hvac_mode=valid_mode,
                )
        except asyncio.TimeoutError:
            logger.warning("Pre-dispatch mode feasibility check timed out for '%s'", valid_entity_id)
            return {
                "dispatched": False,
                "service": "climate.set_hvac_mode",
                "entity_id": valid_entity_id,
                "target_hvac_mode": valid_mode,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": f"Pre-dispatch mode feasibility assessment timed out for '{valid_entity_id}' before dispatch.",
                "reported_hvac_mode": None,
                "hvac_modes": [],
            }
        except Exception as exc:
            logger.warning("Pre-dispatch check failed for climate mode entity '%s': %s", valid_entity_id, exc)
            return {
                "dispatched": False,
                "service": "climate.set_hvac_mode",
                "entity_id": valid_entity_id,
                "target_hvac_mode": valid_mode,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": (
                    f"Pre-dispatch mode feasibility assessment failed for '{valid_entity_id}' "
                    f"({type(exc).__name__}): {exc}"
                ),
                "reported_hvac_mode": None,
                "hvac_modes": [],
            }

        if plan.readiness_status not in ("ready", "already_satisfied"):
            reason_str = "; ".join(plan.reasons) if plan.reasons else f"Status: {plan.readiness_status}"
            logger.warning(
                "Pre-dispatch check: climate mode entity '%s' feasibility check failed: %s",
                valid_entity_id,
                reason_str,
            )
            return {
                "dispatched": False,
                "service": "climate.set_hvac_mode",
                "entity_id": valid_entity_id,
                "target_hvac_mode": valid_mode,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": f"Pre-dispatch mode check failed with status '{plan.readiness_status}': {reason_str}",
                "reported_hvac_mode": plan.current_hvac_mode,
                "hvac_modes": plan.hvac_modes,
            }

        # Verify expected current mode and observed hvac_modes if bound in approval snapshot
        if expected_current_hvac_mode is not None and plan.current_hvac_mode != expected_current_hvac_mode:
            reason = (
                f"Stale state detected before dispatch for '{valid_entity_id}': "
                f"expected current HVAC mode '{expected_current_hvac_mode}', "
                f"but authoritative state reports '{plan.current_hvac_mode}'."
            )
            logger.warning(reason)
            return {
                "dispatched": False,
                "service": "climate.set_hvac_mode",
                "entity_id": valid_entity_id,
                "target_hvac_mode": valid_mode,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": reason,
                "reported_hvac_mode": plan.current_hvac_mode,
                "hvac_modes": plan.hvac_modes,
            }

        if expected_hvac_modes is not None and set(plan.hvac_modes) != set(expected_hvac_modes):
            reason = (
                f"Stale metadata detected before dispatch for '{valid_entity_id}': "
                f"advertised hvac_modes changed from {expected_hvac_modes} to {plan.hvac_modes}."
            )
            logger.warning(reason)
            return {
                "dispatched": False,
                "service": "climate.set_hvac_mode",
                "entity_id": valid_entity_id,
                "target_hvac_mode": valid_mode,
                "http_status": None,
                "dispatch_status": "blocked_precondition",
                "reason": reason,
                "reported_hvac_mode": plan.current_hvac_mode,
                "hvac_modes": plan.hvac_modes,
            }

        if skip_if_already_in_state and plan.readiness_status == "already_satisfied":
            logger.info(
                "Pre-dispatch check: climate entity '%s' is already in HVAC mode '%s'. Mutation skipped.",
                valid_entity_id,
                valid_mode,
            )
            return {
                "dispatched": False,
                "service": "climate.set_hvac_mode",
                "entity_id": valid_entity_id,
                "target_hvac_mode": valid_mode,
                "http_status": None,
                "dispatch_status": "already_satisfied",
                "reason": f"Target climate entity '{valid_entity_id}' is already in HVAC mode '{valid_mode}'.",
                "reported_hvac_mode": plan.current_hvac_mode,
                "hvac_modes": plan.hvac_modes,
            }

        if execution_deadline is not None:
            remaining_post = execution_deadline - asyncio.get_running_loop().time()
            settle_margin = min(0.5, max(min_settle, remaining_post * 0.15))
            max_post_budget = remaining_post - settle_margin
            if max_post_budget <= 0.01:
                return {
                    "dispatched": False,
                    "service": "climate.set_hvac_mode",
                    "entity_id": valid_entity_id,
                    "target_hvac_mode": valid_mode,
                    "http_status": None,
                    "dispatch_status": "blocked_precondition",
                    "reason": "Insufficient remaining execution budget for dispatch.",
                    "reported_hvac_mode": plan.current_hvac_mode,
                    "hvac_modes": plan.hvac_modes,
                }
            post_timeout = min(self._timeout, max_post_budget)
        else:
            post_timeout = self._timeout

        # Atomic replay check-and-add with no intervening await before POST
        if execution_id:
            if execution_id in self._dispatched_executions:
                raise AuthorizationError(
                    f"Execution '{execution_id}' has already been dispatched. Replay is strictly prohibited."
                )
            self._dispatched_executions.add(execution_id)

        url = f"{self._base_url}/api/services/climate/set_hvac_mode"
        headers = self._get_headers()
        payload = {
            "entity_id": valid_entity_id,
            "hvac_mode": valid_mode,
        }

        owns_client = self._http_client is None
        client = (
            self._http_client
            if self._http_client is not None
            else httpx.AsyncClient(timeout=post_timeout, follow_redirects=False)
        )
        try:
            resp = await asyncio.wait_for(
                client.post(url, headers=headers, json=payload, timeout=post_timeout),
                timeout=post_timeout,
            )
            if resp.status_code in (401, 403):
                raise AuthorizationError("Home Assistant rejected climate mode actuation credentials (401/403).")
            if not (200 <= resp.status_code < 300):
                raise ConnectionError(
                    f"Home Assistant returned unexpected HTTP status on service dispatch: {resp.status_code}"
                )

            return {
                "dispatched": True,
                "service": "climate.set_hvac_mode",
                "entity_id": valid_entity_id,
                "target_hvac_mode": valid_mode,
                "http_status": resp.status_code,
                "dispatch_status": "accepted",
                "reported_hvac_mode": plan.current_hvac_mode,
                "hvac_modes": plan.hvac_modes,
            }
        except (httpx.TimeoutException, asyncio.TimeoutError):
            logger.warning(
                "Climate mode actuation dispatch timed out after %ss for %s",
                post_timeout,
                valid_entity_id,
            )
            return {
                "dispatched": True,
                "service": "climate.set_hvac_mode",
                "entity_id": valid_entity_id,
                "target_hvac_mode": valid_mode,
                "http_status": None,
                "dispatch_status": "timeout_uncertain",
                "reported_hvac_mode": plan.current_hvac_mode,
                "hvac_modes": plan.hvac_modes,
            }
        except httpx.RequestError as exc:
            logger.error("Climate mode actuation dispatch failed: %s", type(exc).__name__)
            raise ConnectionError(f"Climate mode actuation dispatch failed: {type(exc).__name__}")
        finally:
            if owns_client:
                await client.aclose()

    async def verify_mode_state(
        self,
        target_entity_id: str,
        expected_hvac_mode: str,
        max_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> VerificationResult:
        """Independently verify reported entity HVAC mode using read-only path.

        Bounded polling: stops when reported HVAC mode matches or timeout expires.
        Zero state-changing requests are made.
        """
        valid_entity_id, valid_mode = validate_climate_mode_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_hvac_mode=expected_hvac_mode,
        )
        timeout = max_timeout if max_timeout is not None else settings.HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS
        interval = (
            poll_interval
            if poll_interval is not None
            else settings.HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS
        )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last_mode: Any = "unknown"
        attempts = 0

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break

            attempts += 1
            try:
                raw = await asyncio.wait_for(
                    self._readonly_client.get_state(valid_entity_id),
                    timeout=remaining,
                )
                if loop.time() > deadline:
                    last_mode = "deadline_exceeded"
                    break
                if not isinstance(raw, dict):
                    last_mode = "invalid_response"
                elif raw.get("entity_id") != valid_entity_id:
                    last_mode = f"entity_mismatch:{raw.get('entity_id')}"
                else:
                    raw_state = raw.get("state")
                    attrs = raw.get("attributes")
                    if not isinstance(raw_state, str) or not raw_state.strip():
                        last_mode = "missing_state"
                    else:
                        reported = raw_state.strip()
                        last_mode = reported
                        if reported.lower() not in ("unavailable", "unreachable", "unknown"):
                            try:
                                observed_modes = validate_observed_hvac_modes(
                                    attrs.get("hvac_modes") if isinstance(attrs, dict) else None
                                )
                                if reported in observed_modes and reported == valid_mode:
                                    return VerificationResult(
                                        passed=True,
                                        details={
                                            "entity_id": valid_entity_id,
                                            "expected_hvac_mode": valid_mode,
                                            "reported_hvac_mode": reported,
                                            "hvac_modes": observed_modes,
                                            "attempts": attempts,
                                            "physical_device_connectivity_claimed": False,
                                        },
                                    )
                            except ValidationError as exc:
                                last_mode = f"metadata_invalid:{exc}"
            except asyncio.TimeoutError:
                last_mode = "verification_timeout"
                break
            except Exception as exc:
                last_mode = f"read_error:{type(exc).__name__}"

            remaining = deadline - loop.time()
            if remaining <= 0:
                break

            await asyncio.sleep(min(interval, remaining))

        return VerificationResult(
            passed=False,
            reason=(
                f"State verification failed for climate entity '{valid_entity_id}': "
                f"expected HVAC mode '{valid_mode}', but reported mode remained '{last_mode}' "
                f"after {attempts} attempts ({timeout}s)."
            ),
            details={
                "entity_id": valid_entity_id,
                "expected_hvac_mode": valid_mode,
                "reported_hvac_mode": last_mode,
                "attempts": attempts,
                "physical_device_connectivity_claimed": False,
            },
        )


    async def create_fan_mode_plan(
        self,
        target_entity_id: str,
        target_fan_mode: str,
    ) -> ClimateFanModeActuationPlan:
        """Create a structured climate fan-mode actuation plan without causing any physical action."""
        valid_entity_id, valid_mode = validate_climate_fan_mode_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_fan_mode=target_fan_mode,
        )
        feasibility = await self._climate_service.assess_fan_mode_feasibility(
            target_entity_id=valid_entity_id,
            target_fan_mode=valid_mode,
        )

        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(minutes=5)).isoformat()
        plan_id = (
            "plan_climate_fan_mode_act_"
            f"{hashlib.sha256((valid_entity_id + valid_mode + now.isoformat()).encode('utf-8')).hexdigest()[:16]}"
        )

        return ClimateFanModeActuationPlan(
            plan_id=plan_id,
            entity_id=valid_entity_id,
            requested_fan_mode=valid_mode,
            current_fan_mode=feasibility.current_fan_mode,
            fan_modes=feasibility.fan_modes,
            supported_features=feasibility.supported_features,
            service="climate.set_fan_mode",
            state_readiness=feasibility.readiness_status,
            is_mutation_needed=feasibility.is_mutation_needed,
            preconditions=feasibility.preconditions,
            expected_postconditions=feasibility.expected_postconditions,
            input_digest=feasibility.input_digest,
            expires_at=expires_at,
            data_classification=feasibility.data_classification,
            is_mutation_performed=False,
            physical_device_connectivity_claimed=False,
        )

    async def dispatch_fan_mode_actuation(
        self,
        target_entity_id: str,
        target_fan_mode: str,
        execution_id: str | None = None,
        expected_current_fan_mode: str | None = None,
        expected_fan_modes: list[str] | None = None,
        expected_supported_features: int | None = None,
        expected_fan_mode_allowlist_digest: str | None = None,
        skip_if_already_in_state: bool = True,
        execution_deadline: float | None = None,
        db: Any = None,
        release_lock_on_accept: bool = True,
    ) -> dict[str, Any]:
        """Dispatch at most one authenticated mutation request to Home Assistant climate.set_fan_mode.

        Retries are strictly prohibited.
        """
        if execution_id and execution_id in self._dispatched_executions:
            raise AuthorizationError(
                f"Execution '{execution_id}' has already been dispatched. Replay is strictly prohibited."
            )

        valid_entity_id, valid_mode = validate_climate_fan_mode_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_fan_mode=target_fan_mode,
        )

        lock_repo = None
        lock_token: str | None = None
        lock_busy_ms: int | None = 2000
        if db is not None:
            from pico.repositories.ha_dispatch_lock_repo import HomeAssistantDispatchLockRepository

            lock_repo = HomeAssistantDispatchLockRepository(db)
            lease_seconds = 30.0
            if execution_deadline is not None:
                rem = max(0.05, execution_deadline - asyncio.get_running_loop().time())
                lease_seconds = rem + 15.0
                lock_busy_ms = min(1000, max(50, int(rem * 500)))
            lock_token = lock_repo.acquire_lock(
                entity_id=valid_entity_id,
                execution_id=execution_id or "direct",
                lease_seconds=lease_seconds,
                reason=f"Fan-mode dispatch for '{valid_entity_id}' -> '{valid_mode}'",
                busy_timeout_ms=lock_busy_ms,
            )
            if lock_token is None:
                return {
                    "dispatched": False,
                    "service": "climate.set_fan_mode",
                    "entity_id": valid_entity_id,
                    "target_fan_mode": valid_mode,
                    "http_status": None,
                    "dispatch_status": "blocked_precondition",
                    "reason": (
                        f"Climate entity '{valid_entity_id}' is currently locked by another active dispatch "
                        "or unresolved uncertain_hold."
                    ),
                    "reported_fan_mode": None,
                    "fan_modes": [],
                    "supported_features": None,
                }

        def _lock_busy_ms() -> int:
            if execution_deadline is not None:
                rem = max(0.05, execution_deadline - asyncio.get_running_loop().time())
                return min(1000, max(50, int(rem * 500)))
            return 2000

        def _release_held_lock() -> None:
            if lock_repo is not None and lock_token is not None:
                lock_repo.release_lock(
                    entity_id=valid_entity_id,
                    owner_token=lock_token,
                    busy_timeout_ms=_lock_busy_ms(),
                )

        def _bound_diag_modes(modes: list[str]) -> list[str]:
            bounded: list[str] = []
            for m in modes[:16]:
                if len(json.dumps(bounded + [m]).encode("utf-8")) > 512:
                    break
                bounded.append(m)
            return bounded

        post_started = False
        try:
            if expected_fan_mode_allowlist_digest is not None:
                current_allowlist = validate_climate_fan_mode_allowlist(allowlist=validate_climate_allowlist())
                if valid_entity_id not in current_allowlist:
                    _release_held_lock()
                    return {
                        "dispatched": False,
                        "service": "climate.set_fan_mode",
                        "entity_id": valid_entity_id,
                        "target_fan_mode": valid_mode,
                        "http_status": None,
                        "dispatch_status": "blocked_precondition",
                        "reason": (
                            f"Target entity '{valid_entity_id}' is no longer in "
                            "HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST."
                        ),
                        "reported_fan_mode": None,
                        "fan_modes": [],
                        "supported_features": None,
                    }
                current_digest = compute_climate_fan_mode_allowlist_digest(
                    valid_entity_id, current_allowlist[valid_entity_id]
                )
                if not hmac.compare_digest(current_digest, expected_fan_mode_allowlist_digest):
                    _release_held_lock()
                    return {
                        "dispatched": False,
                        "service": "climate.set_fan_mode",
                        "entity_id": valid_entity_id,
                        "target_fan_mode": valid_mode,
                        "http_status": None,
                        "dispatch_status": "blocked_precondition",
                        "reason": (
                            f"Stale fan-mode allowlist detected before dispatch for '{valid_entity_id}': "
                            "allowlist digest changed since approval."
                        ),
                        "reported_fan_mode": None,
                        "fan_modes": [],
                        "supported_features": None,
                    }

            min_settle = 0.05
            # Fresh pre-dispatch authoritative feasibility inspection (performed while entity lock is held)
            try:
                if execution_deadline is not None:
                    remaining_preflight = execution_deadline - asyncio.get_running_loop().time()
                    if remaining_preflight <= min_settle:
                        _release_held_lock()
                        return {
                            "dispatched": False,
                            "service": "climate.set_fan_mode",
                            "entity_id": valid_entity_id,
                            "target_fan_mode": valid_mode,
                            "http_status": None,
                            "dispatch_status": "blocked_precondition",
                            "reason": "Insufficient remaining execution budget before preflight inspection.",
                            "reported_fan_mode": None,
                            "fan_modes": [],
                            "supported_features": None,
                        }
                    plan = await asyncio.wait_for(
                        self._climate_service.assess_fan_mode_feasibility(
                            target_entity_id=valid_entity_id,
                            target_fan_mode=valid_mode,
                        ),
                        timeout=remaining_preflight,
                    )
                else:
                    plan = await self._climate_service.assess_fan_mode_feasibility(
                        target_entity_id=valid_entity_id,
                        target_fan_mode=valid_mode,
                    )
            except asyncio.TimeoutError:
                _release_held_lock()
                logger.warning("Pre-dispatch fan-mode feasibility check timed out for '%s'", valid_entity_id)
                return {
                    "dispatched": False,
                    "service": "climate.set_fan_mode",
                    "entity_id": valid_entity_id,
                    "target_fan_mode": valid_mode,
                    "http_status": None,
                    "dispatch_status": "blocked_precondition",
                    "reason": (
                        f"Pre-dispatch fan-mode feasibility assessment timed out for '{valid_entity_id}' "
                        "before dispatch."
                    ),
                    "reported_fan_mode": None,
                    "fan_modes": [],
                    "supported_features": None,
                }
            except Exception as exc:
                _release_held_lock()
                logger.warning("Pre-dispatch check failed for climate fan-mode entity '%s': %s", valid_entity_id, exc)
                return {
                    "dispatched": False,
                    "service": "climate.set_fan_mode",
                    "entity_id": valid_entity_id,
                    "target_fan_mode": valid_mode,
                    "http_status": None,
                    "dispatch_status": "blocked_precondition",
                    "reason": (
                        f"Pre-dispatch fan-mode feasibility assessment failed for '{valid_entity_id}' "
                        f"({type(exc).__name__}): {str(exc)[:256]}"
                    ),
                    "reported_fan_mode": None,
                    "fan_modes": [],
                    "supported_features": None,
                }

            if plan.readiness_status not in ("ready", "already_satisfied"):
                _release_held_lock()
                reason_str = ("; ".join(plan.reasons) if plan.reasons else f"Status: {plan.readiness_status}")[:400]
                logger.warning(
                    "Pre-dispatch check: climate fan-mode entity '%s' feasibility check failed: %s",
                    valid_entity_id,
                    reason_str,
                )
                return {
                    "dispatched": False,
                    "service": "climate.set_fan_mode",
                    "entity_id": valid_entity_id,
                    "target_fan_mode": valid_mode,
                    "http_status": None,
                    "dispatch_status": "blocked_precondition",
                    "reason": (
                        f"Pre-dispatch fan-mode check failed with status '{plan.readiness_status}': {reason_str}"
                    )[:512],
                    "reported_fan_mode": None,
                    "fan_modes": _bound_diag_modes(plan.fan_modes),
                    "supported_features": plan.supported_features,
                }

            if expected_current_fan_mode is not None and plan.current_fan_mode != expected_current_fan_mode:
                _release_held_lock()
                reason = (
                    f"Stale state detected before dispatch for '{valid_entity_id}': "
                    f"expected current fan_mode '{expected_current_fan_mode}', "
                    f"but authoritative state reports '{plan.current_fan_mode}'."
                )[:512]
                logger.warning(reason)
                return {
                    "dispatched": False,
                    "service": "climate.set_fan_mode",
                    "entity_id": valid_entity_id,
                    "target_fan_mode": valid_mode,
                    "http_status": None,
                    "dispatch_status": "blocked_precondition",
                    "reason": reason,
                    "reported_fan_mode": None,
                    "fan_modes": _bound_diag_modes(plan.fan_modes),
                    "supported_features": plan.supported_features,
                }

            if expected_fan_modes is not None and set(plan.fan_modes) != set(expected_fan_modes):
                _release_held_lock()
                reason = (
                    f"Stale metadata detected before dispatch for '{valid_entity_id}': "
                    f"advertised fan_modes changed from {len(expected_fan_modes)} to {len(plan.fan_modes)} modes."
                )
                logger.warning(reason)
                return {
                    "dispatched": False,
                    "service": "climate.set_fan_mode",
                    "entity_id": valid_entity_id,
                    "target_fan_mode": valid_mode,
                    "http_status": None,
                    "dispatch_status": "blocked_precondition",
                    "reason": reason,
                    "reported_fan_mode": None,
                    "fan_modes": _bound_diag_modes(plan.fan_modes),
                    "supported_features": plan.supported_features,
                }

            if expected_supported_features is not None and plan.supported_features != expected_supported_features:
                _release_held_lock()
                reason = (
                    f"Stale capability metadata detected before dispatch for '{valid_entity_id}': "
                    f"supported_features changed from {expected_supported_features} to {plan.supported_features}."
                )
                logger.warning(reason)
                return {
                    "dispatched": False,
                    "service": "climate.set_fan_mode",
                    "entity_id": valid_entity_id,
                    "target_fan_mode": valid_mode,
                    "http_status": None,
                    "dispatch_status": "blocked_precondition",
                    "reason": reason,
                    "reported_fan_mode": None,
                    "fan_modes": _bound_diag_modes(plan.fan_modes),
                    "supported_features": plan.supported_features,
                }

            if skip_if_already_in_state and plan.readiness_status == "already_satisfied":
                _release_held_lock()
                logger.info(
                    "Pre-dispatch check: climate entity '%s' is already in fan mode '%s'. Mutation skipped.",
                    valid_entity_id,
                    valid_mode,
                )
                return {
                    "dispatched": False,
                    "service": "climate.set_fan_mode",
                    "entity_id": valid_entity_id,
                    "target_fan_mode": valid_mode,
                    "http_status": None,
                    "dispatch_status": "already_satisfied",
                    "reason": f"Target climate entity '{valid_entity_id}' is already in fan mode '{valid_mode}'.",
                    "reported_fan_mode": plan.current_fan_mode,
                    "fan_modes": _bound_diag_modes(plan.fan_modes),
                    "supported_features": plan.supported_features,
                }

            if execution_deadline is not None:
                remaining_post = execution_deadline - asyncio.get_running_loop().time()
                settle_margin = min(0.5, max(min_settle, remaining_post * 0.15))
                max_post_budget = remaining_post - settle_margin
                if max_post_budget <= 0.01:
                    _release_held_lock()
                    return {
                        "dispatched": False,
                        "service": "climate.set_fan_mode",
                        "entity_id": valid_entity_id,
                        "target_fan_mode": valid_mode,
                        "http_status": None,
                        "dispatch_status": "blocked_precondition",
                        "reason": "Insufficient remaining execution budget for dispatch.",
                        "reported_fan_mode": None,
                        "fan_modes": _bound_diag_modes(plan.fan_modes),
                        "supported_features": plan.supported_features,
                    }
                post_timeout = min(self._timeout, max_post_budget)
            else:
                post_timeout = self._timeout

            # Atomic replay check-and-add with no intervening await before POST
            if execution_id:
                if execution_id in self._dispatched_executions:
                    _release_held_lock()
                    raise AuthorizationError(
                        f"Execution '{execution_id}' has already been dispatched. Replay is strictly prohibited."
                    )
                self._dispatched_executions.add(execution_id)

            url = f"{self._base_url}/api/services/climate/set_fan_mode"
            headers = self._get_headers()
            payload = {
                "entity_id": valid_entity_id,
                "fan_mode": valid_mode,
            }
            owns_client = self._http_client is None
            client = (
                self._http_client
                if self._http_client is not None
                else httpx.AsyncClient(timeout=post_timeout, follow_redirects=False)
            )
            if lock_repo is not None and lock_token is not None:
                if not lock_repo.mark_dispatching(
                    entity_id=valid_entity_id,
                    owner_token=lock_token,
                    busy_timeout_ms=_lock_busy_ms(),
                ):
                    if owns_client:
                        await client.aclose()
                    raise AuthorizationError(
                        f"Lost entity dispatch lock ownership for '{valid_entity_id}' before POST."
                    )
            post_started = True
        except BaseException:
            if not post_started:
                _release_held_lock()
            raise
        try:
            resp = await asyncio.wait_for(
                client.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=post_timeout,
                    follow_redirects=False,
                ),
                timeout=post_timeout,
            )
            if resp.status_code in (401, 403):
                _release_held_lock()
                raise AuthorizationError("Home Assistant rejected climate fan-mode actuation credentials (401/403).")
            if not (200 <= resp.status_code < 300):
                _release_held_lock()
                raise ConnectionError(
                    f"Home Assistant returned unexpected HTTP status on service dispatch: {resp.status_code}"
                )

            if release_lock_on_accept:
                _release_held_lock()
            return {
                "dispatched": True,
                "service": "climate.set_fan_mode",
                "entity_id": valid_entity_id,
                "target_fan_mode": valid_mode,
                "http_status": resp.status_code,
                "dispatch_status": "accepted",
                "reported_fan_mode": None,
                "fan_modes": plan.fan_modes[:16],
                "fan_modes_count": len(plan.fan_modes),
                "supported_features": plan.supported_features,
                "lock_token": lock_token,
            }
        except (httpx.TimeoutException, asyncio.TimeoutError):
            uncertain_hold_persisted = False
            uncertain_hold_error: str | None = None
            if lock_repo is not None and lock_token is not None:
                try:
                    uncertain_hold_persisted = bool(
                        lock_repo.mark_uncertain_hold(
                            entity_id=valid_entity_id,
                            owner_token=lock_token,
                            reason=f"Ambiguous dispatch timeout after {post_timeout}s for '{valid_entity_id}'.",
                            busy_timeout_ms=_lock_busy_ms(),
                        )
                    )
                    if not uncertain_hold_persisted:
                        uncertain_hold_error = "mark_uncertain_hold updated 0 rows"
                except Exception as hold_exc:
                    uncertain_hold_error = f"{type(hold_exc).__name__}: {str(hold_exc)[:128]}"
                    logger.error(
                        "Failed to persist uncertain_hold for '%s' after dispatch timeout: %s",
                        valid_entity_id,
                        uncertain_hold_error,
                    )
            logger.warning(
                "Climate fan-mode actuation dispatch timed out after %ss for %s",
                post_timeout,
                valid_entity_id,
            )
            timeout_payload: dict[str, Any] = {
                "dispatched": True,
                "service": "climate.set_fan_mode",
                "entity_id": valid_entity_id,
                "target_fan_mode": valid_mode,
                "http_status": None,
                "dispatch_status": "timeout_uncertain",
                "reported_fan_mode": None,
                "fan_modes": plan.fan_modes[:16],
                "fan_modes_count": len(plan.fan_modes),
                "supported_features": plan.supported_features,
                "lock_token": lock_token,
                "uncertain_hold_persisted": uncertain_hold_persisted,
            }
            if uncertain_hold_error is not None:
                timeout_payload["uncertain_hold_error"] = uncertain_hold_error
            return timeout_payload
        except httpx.RequestError as exc:
            if isinstance(exc, httpx.ConnectError):
                try:
                    _release_held_lock()
                except Exception as rel_exc:
                    logger.error(
                        "Failed to release lock for '%s' after ConnectError: %s",
                        valid_entity_id,
                        type(rel_exc).__name__,
                    )
            elif lock_repo is not None and lock_token is not None:
                try:
                    lock_repo.mark_uncertain_hold(
                        entity_id=valid_entity_id,
                        owner_token=lock_token,
                        reason=f"Ambiguous dispatch transport error ({type(exc).__name__}) for '{valid_entity_id}'.",
                        busy_timeout_ms=_lock_busy_ms(),
                    )
                except Exception as hold_exc:
                    logger.error(
                        "Failed to persist uncertain_hold for '%s' after transport error: %s",
                        valid_entity_id,
                        type(hold_exc).__name__,
                    )
            logger.error("Climate fan-mode actuation dispatch failed: %s", type(exc).__name__)
            raise ConnectionError(f"Climate fan-mode actuation dispatch failed: {type(exc).__name__}")
        except asyncio.CancelledError:
            if lock_repo is not None and lock_token is not None:
                try:
                    lock_repo.mark_uncertain_hold(
                        entity_id=valid_entity_id,
                        owner_token=lock_token,
                        reason=f"Ambiguous cancelled dispatch for '{valid_entity_id}'.",
                        busy_timeout_ms=_lock_busy_ms(),
                    )
                except Exception as hold_exc:
                    logger.error(
                        "Failed to persist uncertain_hold for '%s' after cancellation: %s",
                        valid_entity_id,
                        type(hold_exc).__name__,
                    )
            raise
        finally:
            if owns_client:
                await client.aclose()

    async def verify_fan_mode_state(
        self,
        target_entity_id: str,
        expected_fan_mode: str,
        max_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> VerificationResult:
        """Independently verify reported entity fan_mode using read-only path.

        Bounded polling against a single monotonic deadline: stops when reported fan_mode matches or deadline expires.
        Zero state-changing requests are made.
        """
        valid_entity_id, valid_mode = validate_climate_fan_mode_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_fan_mode=expected_fan_mode,
        )
        timeout = max_timeout if max_timeout is not None else settings.HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS
        interval = (
            poll_interval
            if poll_interval is not None
            else settings.HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS
        )
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValidationError(
                f"Invalid verification max_timeout ({timeout!r}): must be a finite number > 0."
            )
        if (
            isinstance(interval, bool)
            or not isinstance(interval, (int, float))
            or not math.isfinite(interval)
            or interval <= 0
        ):
            raise ValidationError(
                f"Invalid verification poll_interval ({interval!r}): must be a finite number > 0."
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last_mode: str | None = None
        diagnostic_status: str | None = None
        attempts = 0

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break

            attempts += 1
            try:
                raw = await asyncio.wait_for(
                    self._readonly_client.get_state(valid_entity_id),
                    timeout=remaining,
                )
                if loop.time() > deadline:
                    diagnostic_status = "deadline_exceeded"
                    break
                if not isinstance(raw, dict):
                    diagnostic_status = "invalid_response"
                elif raw.get("entity_id") != valid_entity_id:
                    diagnostic_status = "entity_mismatch"
                else:
                    raw_state = raw.get("state")
                    attrs = raw.get("attributes")
                    if not isinstance(raw_state, str) or not raw_state.strip():
                        diagnostic_status = "missing_state"
                    elif raw_state.strip().lower() in ("unavailable", "unreachable", "unknown"):
                        diagnostic_status = f"entity_state:{raw_state.strip()[:32]}"
                    elif not isinstance(attrs, dict):
                        diagnostic_status = "missing_attributes"
                    else:
                        try:
                            features = validate_fan_mode_supported_features(attrs.get("supported_features"))
                            if (features & HA_CLIMATE_FEATURE_FAN_MODE) == 0:
                                diagnostic_status = "unsupported_capability"
                            else:
                                observed_modes = validate_observed_fan_modes(attrs.get("fan_modes"))
                                raw_fan_mode = attrs.get("fan_mode")
                                if not isinstance(raw_fan_mode, str) or not raw_fan_mode.strip():
                                    diagnostic_status = "missing_fan_mode"
                                else:
                                    reported = validate_fan_mode_value(raw_fan_mode, field_name="fan_mode")
                                    last_mode = reported
                                    diagnostic_status = None
                                    if (
                                        reported.lower() not in ("unavailable", "unreachable", "unknown")
                                        and reported in observed_modes
                                        and reported == valid_mode
                                    ):
                                        return VerificationResult(
                                            passed=True,
                                            details={
                                                "entity_id": valid_entity_id,
                                                "expected_fan_mode": valid_mode,
                                                "reported_fan_mode": reported,
                                                "fan_modes": observed_modes[:16],
                                                "fan_modes_count": len(observed_modes),
                                                "supported_features": features,
                                                "attempts": attempts,
                                                "physical_device_connectivity_claimed": False,
                                            },
                                        )
                        except ValidationError:
                            diagnostic_status = "metadata_invalid"
            except asyncio.TimeoutError:
                diagnostic_status = "verification_timeout"
                break
            except Exception as exc:
                diagnostic_status = f"read_error:{type(exc).__name__}"

            remaining = deadline - loop.time()
            if remaining <= 0:
                break

            await asyncio.sleep(min(interval, remaining))

        observed_desc = last_mode if last_mode is not None else (diagnostic_status or "unknown")
        details: dict[str, Any] = {
            "entity_id": valid_entity_id,
            "expected_fan_mode": valid_mode,
            "reported_fan_mode": last_mode,
            "attempts": attempts,
            "physical_device_connectivity_claimed": False,
        }
        if diagnostic_status is not None:
            details["diagnostic_status"] = diagnostic_status

        return VerificationResult(
            passed=False,
            reason=(
                f"State verification failed for climate entity '{valid_entity_id}': "
                f"expected fan_mode '{valid_mode}', but observed '{observed_desc}' "
                f"after {attempts} attempts ({timeout}s)."
            ),
            details=details,
        )
