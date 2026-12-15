import json
import math
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

from pico.capabilities.base import (
    BaseCapability,
    CapabilityMetadata,
    ExecutionContext,
    ExecutionResult,
    RiskTier,
    VerificationResult,
)
from pico.homeassistant.actuation import (
    HomeAssistantActuationService,
    HomeAssistantClimateActuationService,
    HomeAssistantSwitchActuationService,
    validate_actuation_preconditions,
    validate_climate_actuation_preconditions,
    validate_climate_dual_setpoint_actuation_preconditions,
    validate_climate_fan_mode_actuation_preconditions,
    validate_climate_mode_actuation_preconditions,
    validate_switch_actuation_preconditions,
)
from pico.core.errors import ValidationError
from pico.homeassistant.climate import (
    HA_CLIMATE_FEATURE_FAN_MODE,
    compute_climate_fan_mode_allowlist_digest,
    compute_climate_mode_allowlist_digest,
    get_trusted_climate_fan_mode_snapshot,
    get_trusted_climate_mode_snapshot,
    validate_climate_allowlist,
    validate_climate_fan_mode_allowlist,
    validate_climate_grid_origins,
    validate_climate_mode_allowlist,
    validate_fan_mode_supported_features,
    validate_fan_mode_value,
    validate_hvac_mode_value,
    validate_observed_fan_modes,
    validate_observed_hvac_modes,
)
from pico.homeassistant.contracts import (
    ClimateActuationResult,
    SwitchActuationResult,
    TestLightActuationResult,
)


class HomeAssistantTestLightActuationInput(BaseModel):
    target_state: Literal["on", "off"] = Field(
        description="Explicit target state: 'on' or 'off'. Toggle is strictly prohibited."
    )
    target_entity_id: str | None = Field(
        default=None,
        description="Optional target entity ID. If supplied, must strictly match configured test light.",
    )
    reason: str | None = Field(
        default=None,
        description="Optional human-readable reason for actuation.",
    )

    @model_validator(mode="after")
    def validate_target_entity(self) -> "HomeAssistantTestLightActuationInput":
        if self.target_entity_id is not None:
            validate_actuation_preconditions(target_entity_id=self.target_entity_id, operation=self.target_state)
        return self


class HomeAssistantTestLightActuationOutput(BaseModel):
    success: bool
    entity_id: str
    requested_state: str
    reported_state: str
    dispatch_status: str
    verification_status: str
    verification_details: dict[str, Any] = Field(default_factory=dict)
    message: str
    physical_device_connectivity_claimed: bool = False


class HomeAssistantTestLightActuationCapability(BaseCapability):
    """Milestone P7.3: Actuate the single configured Home Assistant test light.

    Consequential action: Requires explicit human operator approval bound to SHA-256 digest.
    Risk Tier: HIGH.
    Retries: Strictly 0.
    Target: Strictly the single configured test light entity.
    """

    metadata = CapabilityMetadata(
        capability_id="homeassistant.test_light_actuate",
        version="1.0.0",
        name="Home Assistant Test Light Actuation",
        description=(
            "Actuate the single configured Home Assistant test light to 'on' or 'off'. "
            "Requires explicit human approval, strictly bounds target entity to configuration, "
            "and requires independent read-after-write state verification."
        ),
        risk_tier=RiskTier.HIGH,
        required_permission="homeassistant:actuate",
        required_classification="INTERNAL",
        timeout_seconds=15.0,
        max_output_bytes=4096,
        idempotent=False,
        max_retries=0,
        consequential=True,
        preconditions=[
            "Home Assistant integration and physical actuation are explicitly enabled",
            "Target entity strictly equals HOME_ASSISTANT_P7_TEST_LIGHT_ENTITY_ID",
            "Human operator approval ticket is valid and matches input digest",
        ],
        expected_effects=[
            "Dispatches exactly one service call (turn_on or turn_off)",
            "Independent read-only state check verifies target state",
        ],
    )
    input_model = HomeAssistantTestLightActuationInput
    output_model = HomeAssistantTestLightActuationOutput

    def __init__(self, service: HomeAssistantActuationService | None = None) -> None:
        self._service = service

    def _get_service(self) -> HomeAssistantActuationService:
        if self._service:
            return self._service
        return HomeAssistantActuationService()

    async def execute(
        self, input_data: dict[str, Any], context: ExecutionContext
    ) -> ExecutionResult:
        # Precondition check before any network mutation
        target_state: Literal["on", "off"] = input_data.get("target_state")  # type: ignore[assignment]
        target_entity_id = input_data.get("target_entity_id")

        service = self._get_service()
        configured_id = validate_actuation_preconditions(
            target_entity_id=target_entity_id,
            operation=target_state,
        )

        # Single auditable dispatch point
        try:
            dispatch_res = await service.dispatch_actuation(
                target_state=target_state,
                target_entity_id=target_entity_id,
                execution_id=context.execution_id,
            )
        except Exception as exc:
            return ExecutionResult(
                success=False,
                error_message=f"Actuation dispatch rejected or failed: {str(exc)}",
                evidence={"dispatch_attempted": True, "error": str(exc)},
            )

        dispatch_status = dispatch_res.get("dispatch_status", "unknown")

        output = HomeAssistantTestLightActuationOutput(
            success=True,
            entity_id=configured_id,
            requested_state=target_state,
            reported_state="pending_verification",
            dispatch_status=dispatch_status,
            verification_status="pending",
            verification_details={},
            message=f"Test light '{configured_id}' service dispatch '{dispatch_status}'. Pending independent verification.",
            physical_device_connectivity_claimed=False,
        )

        return ExecutionResult(
            success=True,
            output_data=output.model_dump(),
            evidence={
                "dispatch": dispatch_res,
            },
        )

    async def verify(
        self,
        input_data: dict[str, Any],
        output_data: dict[str, Any],
        evidence: dict[str, Any],
        context: ExecutionContext,
    ) -> VerificationResult:
        try:
            self.output_model.model_validate(output_data)

            # Invariant: Never claim physical device connectivity
            if output_data.get("physical_device_connectivity_claimed") is True:
                return VerificationResult(
                    passed=False,
                    reason="Capability erroneously claimed physical device connectivity.",
                )

            service = self._get_service()
            target_state = input_data.get("target_state")
            target_entity_id = input_data.get("target_entity_id")

            # Independent read-after-write state verification using read-only path
            ver_res = await service.verify_state(
                expected_state=target_state,
                target_entity_id=target_entity_id,
            )

            # Update output_data with verification result
            output_data["verification_status"] = "verified" if ver_res.passed else "failed"
            output_data["reported_state"] = ver_res.details.get("reported_state", "unknown")
            output_data["verification_details"] = ver_res.details
            output_data["success"] = ver_res.passed
            output_data["message"] = (
                f"Test light '{output_data['entity_id']}' verified in state '{target_state}'."
                if ver_res.passed
                else f"Test light '{output_data['entity_id']}' actuation verification failed: {ver_res.reason}"
            )

            if not ver_res.passed:
                return VerificationResult(
                    passed=False,
                    reason=ver_res.reason,
                    details=ver_res.details,
                )

            return VerificationResult(
                passed=True,
                details=ver_res.details,
            )
        except Exception as exc:
            return VerificationResult(
                passed=False,
                reason=f"Independent verifier failed schema or semantic check: {str(exc)}",
                details={"error": str(exc)},
            )


class HomeAssistantSwitchActuationInput(BaseModel):
    target_entity_id: str = Field(
        description="Exact allowlisted switch entity ID (e.g. 'switch.living_room_plug')."
    )
    target_state: Literal["on", "off"] = Field(
        description="Explicit target state: 'on' or 'off'. Toggle is strictly prohibited."
    )
    reason: str | None = Field(
        default=None,
        description="Optional human-readable reason for actuation.",
    )

    @model_validator(mode="after")
    def validate_target_entity(self) -> "HomeAssistantSwitchActuationInput":
        validate_switch_actuation_preconditions(
            target_entity_id=self.target_entity_id,
            operation=self.target_state,
        )
        return self


class HomeAssistantSwitchActuationOutput(BaseModel):
    success: bool
    entity_id: str
    requested_state: str
    reported_state: str
    dispatch_status: str
    verification_status: str
    verification_details: dict[str, Any] = Field(default_factory=dict)
    message: str
    physical_device_connectivity_claimed: bool = False


class HomeAssistantSwitchActuationCapability(BaseCapability):
    """Milestone P7.4.1: Actuate an explicitly allowlisted Home Assistant switch entity.

    Consequential action: Requires explicit human operator approval bound to SHA-256 digest.
    Risk Tier: HIGH.
    Retries: Strictly 0.
    Target: Strictly an exact entity ID in HOME_ASSISTANT_SWITCH_ALLOWLIST.
    """

    metadata = CapabilityMetadata(
        capability_id="homeassistant.allowlisted_switch_actuate",
        version="1.0.0",
        name="Home Assistant Allowlisted Switch Actuation",
        description=(
            "Actuate an explicitly configured and allowlisted Home Assistant switch to 'on' or 'off'. "
            "Requires explicit human approval, strictly bounds target entity to configuration, "
            "and requires independent read-after-write state verification."
        ),
        risk_tier=RiskTier.HIGH,
        required_permission="homeassistant:actuate",
        required_classification="INTERNAL",
        timeout_seconds=15.0,
        max_output_bytes=4096,
        idempotent=False,
        max_retries=0,
        consequential=True,
        preconditions=[
            "Home Assistant integration, physical actuation, and Stage C switch actuation are explicitly enabled",
            "Target entity is explicitly present in HOME_ASSISTANT_SWITCH_ALLOWLIST",
            "Human operator approval ticket is valid and matches input digest",
        ],
        expected_effects=[
            "Dispatches at most one service call (turn_on or turn_off)",
            "Independent read-only state check verifies target state",
        ],
    )
    input_model = HomeAssistantSwitchActuationInput
    output_model = HomeAssistantSwitchActuationOutput

    def __init__(self, service: HomeAssistantSwitchActuationService | None = None) -> None:
        self._service = service

    def _get_service(self) -> HomeAssistantSwitchActuationService:
        if self._service:
            return self._service
        return HomeAssistantSwitchActuationService()

    async def execute(
        self, input_data: dict[str, Any], context: ExecutionContext
    ) -> ExecutionResult:
        target_state: Literal["on", "off"] = input_data.get("target_state")  # type: ignore[assignment]
        target_entity_id = input_data.get("target_entity_id", "")

        service = self._get_service()
        validated_id = validate_switch_actuation_preconditions(
            target_entity_id=target_entity_id,
            operation=target_state,
        )

        try:
            dispatch_res = await service.dispatch_actuation(
                target_entity_id=validated_id,
                target_state=target_state,
                execution_id=context.execution_id,
            )
        except Exception as exc:
            return ExecutionResult(
                success=False,
                error_message=f"Actuation dispatch rejected or failed: {str(exc)}",
                evidence={"dispatch_attempted": True, "error": str(exc)},
            )

        dispatch_status = dispatch_res.get("dispatch_status", "unknown")

        if dispatch_status == "blocked_precondition":
            reason = dispatch_res.get("reason", "Precondition could not be established.")
            output = HomeAssistantSwitchActuationOutput(
                success=False,
                entity_id=validated_id,
                requested_state=target_state,
                reported_state=dispatch_res.get("reported_state", "unknown"),
                dispatch_status="blocked_precondition",
                verification_status="blocked",
                verification_details={"reason": reason, "dispatch": dispatch_res},
                message=f"Switch '{validated_id}' actuation blocked: {reason}",
                physical_device_connectivity_claimed=False,
            )
            return ExecutionResult(
                success=False,
                output_data=output.model_dump(),
                error_message=f"Actuation dispatch blocked: {reason}",
                evidence={"dispatch": dispatch_res},
            )

        if dispatch_status == "already_satisfied":
            output = HomeAssistantSwitchActuationOutput(
                success=True,
                entity_id=validated_id,
                requested_state=target_state,
                reported_state=target_state,
                dispatch_status="already_satisfied",
                verification_status="pending",
                verification_details={},
                message=f"Switch '{validated_id}' already in requested state '{target_state}'. Pending independent verification.",
                physical_device_connectivity_claimed=False,
            )
            return ExecutionResult(
                success=True,
                output_data=output.model_dump(),
                evidence={"dispatch": dispatch_res},
            )

        output = HomeAssistantSwitchActuationOutput(
            success=True,
            entity_id=validated_id,
            requested_state=target_state,
            reported_state="pending_verification",
            dispatch_status=dispatch_status,
            verification_status="pending",
            verification_details={},
            message=f"Switch '{validated_id}' service dispatch '{dispatch_status}'. Pending independent verification.",
            physical_device_connectivity_claimed=False,
        )

        return ExecutionResult(
            success=True,
            output_data=output.model_dump(),
            evidence={
                "dispatch": dispatch_res,
            },
        )

    async def verify(
        self,
        input_data: dict[str, Any],
        output_data: dict[str, Any],
        evidence: dict[str, Any],
        context: ExecutionContext,
    ) -> VerificationResult:
        try:
            self.output_model.model_validate(output_data)

            # Invariant: Never claim physical device connectivity
            if output_data.get("physical_device_connectivity_claimed") is True:
                return VerificationResult(
                    passed=False,
                    reason="Capability erroneously claimed physical device connectivity.",
                )

            if output_data.get("dispatch_status") == "blocked_precondition":
                return VerificationResult(
                    passed=False,
                    reason="Capability dispatch was blocked at precondition check.",
                    details=output_data.get("verification_details", {}),
                )

            service = self._get_service()
            target_state = input_data.get("target_state")
            target_entity_id = input_data.get("target_entity_id")

            ver_res = await service.verify_state(
                target_entity_id=target_entity_id,
                expected_state=target_state,
            )

            output_data["verification_status"] = "verified" if ver_res.passed else "failed"
            output_data["reported_state"] = ver_res.details.get("reported_state", "unknown")
            output_data["verification_details"] = ver_res.details
            output_data["success"] = ver_res.passed
            output_data["message"] = (
                f"Switch '{output_data['entity_id']}' verified in state '{target_state}'."
                if ver_res.passed
                else f"Switch '{output_data['entity_id']}' actuation verification failed: {ver_res.reason}"
            )

            if not ver_res.passed:
                return VerificationResult(
                    passed=False,
                    reason=ver_res.reason,
                    details=ver_res.details,
                )

            return VerificationResult(
                passed=True,
                details=ver_res.details,
            )
        except Exception as exc:
            return VerificationResult(
                passed=False,
                reason=f"Independent verifier failed schema or semantic check: {str(exc)}",
                details={"error": str(exc)},
            )


class HomeAssistantClimateActuationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_entity_id: str = Field(
        description="Exact climate entity ID in the Stage D climate allowlist."
    )
    target_temperature: float = Field(
        description="Explicit target temperature setpoint. Must be a finite number."
    )
    target_unit: str | None = Field(
        default=None,
        description="Optional explicit temperature unit (e.g. '°C', '°F').",
    )
    reason: str | None = Field(
        default=None,
        description="Optional human-readable reason for climate setpoint actuation.",
    )
    expected_grid_origin: float | None = Field(
        default=None,
        description="Trusted server-configured grid origin bound into the execution input and approval digest.",
    )
    expected_grid_origin_unit: str | None = Field(
        default=None,
        description="Trusted server-configured grid origin unit bound into the execution input and approval digest.",
    )

    @model_validator(mode="before")
    @classmethod
    def reject_untrusted_grid_origin(cls, data: Any) -> Any:
        if isinstance(data, dict) and "grid_origin" in data:
            raise ValueError(
                "Client-supplied 'grid_origin' is forbidden. Grid origins are server-side "
                "operator configurations and cannot be supplied or overridden in actuation requests."
            )
        return data

    @model_validator(mode="after")
    def validate_preconditions(self) -> "HomeAssistantClimateActuationInput":
        validate_climate_actuation_preconditions(
            target_entity_id=self.target_entity_id,
            target_temperature=self.target_temperature,
            target_unit=self.target_unit,
        )
        return self


class HomeAssistantClimateActuationOutput(BaseModel):
    success: bool
    entity_id: str
    requested_temperature: float
    requested_unit: str | None = None
    reported_temperature: float | None = None
    reported_mode: str | None = None
    dispatch_status: str
    verification_status: str
    verification_details: dict[str, Any] = Field(default_factory=dict)
    message: str
    physical_device_connectivity_claimed: bool = False


class HomeAssistantClimateActuationCapability(BaseCapability):
    """Milestone P7.4.2.2: Actuate an explicitly allowlisted Home Assistant climate entity setpoint.

    Consequential action: Requires explicit human operator approval bound to SHA-256 digest.
    Risk Tier: HIGH.
    Retries: Strictly 0.
    Target: Strictly an exact entity ID in HOME_ASSISTANT_CLIMATE_ALLOWLIST.
    """

    metadata = CapabilityMetadata(
        capability_id="homeassistant.allowlisted_climate_setpoint_actuate",
        version="1.0.0",
        name="Home Assistant Allowlisted Climate Setpoint Actuation",
        description=(
            "Actuate an explicitly configured and allowlisted Home Assistant climate entity to a verified single target temperature setpoint. "
            "Requires explicit human approval, strictly bounds target entity to configuration, verifies decimal-safe step alignment against "
            "trusted server grid origin, requires active compatible operating mode (heat or cool), and requires independent read-after-write state verification."
        ),
        risk_tier=RiskTier.HIGH,
        required_permission="homeassistant:actuate",
        required_classification="INTERNAL",
        timeout_seconds=15.0,
        max_output_bytes=4096,
        idempotent=False,
        max_retries=0,
        consequential=True,
        preconditions=[
            "Home Assistant integration, physical actuation, climate awareness, and Stage D climate actuation are explicitly enabled",
            "Target entity is explicitly present in HOME_ASSISTANT_CLIMATE_ALLOWLIST",
            "Target operating mode is compatible ('heat' or 'cool')",
            "Setpoint is within operating bounds and aligns with server-configured grid origin",
            "Human operator approval ticket is valid and matches input digest",
        ],
        expected_effects=[
            "Dispatches at most one service call (climate.set_temperature)",
            "Independent read-only state check verifies reported target temperature",
        ],
    )
    input_model = HomeAssistantClimateActuationInput
    output_model = HomeAssistantClimateActuationOutput

    def __init__(self, service: HomeAssistantClimateActuationService | None = None) -> None:
        self._service = service

    def _get_service(self) -> HomeAssistantClimateActuationService:
        if self._service:
            return self._service
        return HomeAssistantClimateActuationService()

    def prepare_input(self, input_data: dict[str, Any], db: Any = None) -> dict[str, Any]:
        """Enriches and binds the trusted server-configured climate grid origin and unit.

        Fails closed if caller attempts to forge, substitute, or tamper with grid origin.
        """
        data = dict(input_data)
        entity_id = data.get("target_entity_id")
        if not entity_id or not isinstance(entity_id, str):
            return data

        clean_id = entity_id.strip()

        # Resolve server-configured grid origin for this entity
        effective_origin: float | None = None
        effective_unit: str | None = None
        try:
            current_allowlist = validate_climate_allowlist()
            origins_map = validate_climate_grid_origins(allowlist=current_allowlist)
            if clean_id in origins_map:
                effective_origin = origins_map[clean_id]["origin"]
                effective_unit = origins_map[clean_id]["unit"]
        except Exception:
            # If invalid or cannot be loaded, keep as None; validation will fail downstream
            pass

        # Protect against client tampering
        if "expected_grid_origin" in data and data["expected_grid_origin"] is not None:
            if data["expected_grid_origin"] != effective_origin:
                raise ValidationError(
                    "Caller-supplied expected_grid_origin does not match trusted server-configured grid origin."
                )
        if "expected_grid_origin_unit" in data and data["expected_grid_origin_unit"] is not None:
            if data["expected_grid_origin_unit"] != effective_unit:
                raise ValidationError(
                    "Caller-supplied expected_grid_origin_unit does not match trusted server-configured grid origin unit."
                )

        data["expected_grid_origin"] = effective_origin
        data["expected_grid_origin_unit"] = effective_unit
        return data

    async def execute(
        self, input_data: dict[str, Any], context: ExecutionContext
    ) -> ExecutionResult:
        target_entity_id = input_data.get("target_entity_id", "")
        target_temperature = input_data.get("target_temperature")
        target_unit = input_data.get("target_unit")

        service = self._get_service()
        validated_id = validate_climate_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_temperature=target_temperature,
            target_unit=target_unit,
        )

        try:
            dispatch_res = await service.dispatch_actuation(
                target_entity_id=validated_id,
                target_temperature=float(target_temperature),
                target_unit=target_unit,
                execution_id=context.execution_id,
            )
        except Exception as exc:
            return ExecutionResult(
                success=False,
                error_message=f"Climate actuation dispatch rejected or failed: {str(exc)}",
                evidence={"dispatch_attempted": True, "error": str(exc)},
            )

        dispatch_status = dispatch_res.get("dispatch_status", "unknown")

        if dispatch_status == "blocked_precondition":
            reason = dispatch_res.get("reason", "Precondition could not be established.")
            output = HomeAssistantClimateActuationOutput(
                success=False,
                entity_id=validated_id,
                requested_temperature=float(target_temperature),
                requested_unit=target_unit,
                reported_temperature=dispatch_res.get("reported_temperature"),
                reported_mode=dispatch_res.get("reported_mode"),
                dispatch_status="blocked_precondition",
                verification_status="blocked",
                verification_details={"reason": reason, "dispatch": dispatch_res},
                message=f"Climate entity '{validated_id}' actuation blocked: {reason}",
                physical_device_connectivity_claimed=False,
            )
            return ExecutionResult(
                success=False,
                output_data=output.model_dump(),
                error_message=f"Climate actuation dispatch blocked: {reason}",
                evidence={"dispatch": dispatch_res},
            )

        if dispatch_status == "already_satisfied":
            output = HomeAssistantClimateActuationOutput(
                success=True,
                entity_id=validated_id,
                requested_temperature=float(target_temperature),
                requested_unit=target_unit,
                reported_temperature=dispatch_res.get("reported_temperature"),
                reported_mode=dispatch_res.get("reported_mode"),
                dispatch_status="already_satisfied",
                verification_status="pending",
                verification_details={},
                message=f"Climate entity '{validated_id}' already at requested target temperature {target_temperature}. Pending independent verification.",
                physical_device_connectivity_claimed=False,
            )
            return ExecutionResult(
                success=True,
                output_data=output.model_dump(),
                evidence={"dispatch": dispatch_res},
            )

        output = HomeAssistantClimateActuationOutput(
            success=True,
            entity_id=validated_id,
            requested_temperature=float(target_temperature),
            requested_unit=target_unit,
            reported_temperature=dispatch_res.get("reported_temperature"),
            reported_mode=dispatch_res.get("reported_mode"),
            dispatch_status=dispatch_status,
            verification_status="pending",
            verification_details={},
            message=(
                f"Climate entity '{validated_id}' service dispatch '{dispatch_status}'. "
                "Pending independent verification."
            ),
            physical_device_connectivity_claimed=False,
        )

        return ExecutionResult(
            success=True,
            output_data=output.model_dump(),
            evidence={"dispatch": dispatch_res},
        )

    async def verify(
        self,
        input_data: dict[str, Any],
        output_data: dict[str, Any],
        evidence: dict[str, Any],
        context: ExecutionContext,
    ) -> VerificationResult:
        try:
            self.output_model.model_validate(output_data)

            # Invariant: Never claim physical device connectivity
            if output_data.get("physical_device_connectivity_claimed") is True:
                return VerificationResult(
                    passed=False,
                    reason="Capability erroneously claimed physical device connectivity.",
                )

            if output_data.get("dispatch_status") == "blocked_precondition":
                return VerificationResult(
                    passed=False,
                    reason="Capability dispatch was blocked at precondition check.",
                    details=output_data.get("verification_details", {}),
                )

            service = self._get_service()
            target_temperature = input_data.get("target_temperature")
            target_entity_id = input_data.get("target_entity_id")
            target_unit = input_data.get("target_unit")

            ver_res = await service.verify_state(
                target_entity_id=target_entity_id,
                expected_temperature=float(target_temperature),
                target_unit=target_unit,
            )

            output_data["verification_status"] = "verified" if ver_res.passed else "failed"
            output_data["reported_temperature"] = ver_res.details.get("reported_temperature")
            output_data["verification_details"] = ver_res.details
            output_data["success"] = ver_res.passed
            unit_str = f" {target_unit}" if target_unit else ""
            output_data["message"] = (
                f"Climate entity '{output_data['entity_id']}' verified at target temperature {target_temperature}{unit_str}."
                if ver_res.passed
                else f"Climate entity '{output_data['entity_id']}' actuation verification failed: {ver_res.reason}"
            )

            if not ver_res.passed:
                return VerificationResult(
                    passed=False,
                    reason=ver_res.reason,
                    details=ver_res.details,
                )

            return VerificationResult(
                passed=True,
                details=ver_res.details,
            )
        except Exception as exc:
            return VerificationResult(
                passed=False,
                reason=f"Independent verifier failed schema or semantic check: {str(exc)}",
                details={"error": str(exc)},
            )


class HomeAssistantClimateDualSetpointActuationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_entity_id: str = Field(
        description="Exact climate entity ID in the Stage D climate allowlist."
    )
    target_temp_low: float = Field(
        allow_inf_nan=False,
        description="Explicit lower target temperature setpoint. Must be a finite number.",
    )
    target_temp_high: float = Field(
        allow_inf_nan=False,
        description="Explicit upper target temperature setpoint. Must be a finite number.",
    )
    target_unit: str | None = Field(
        default=None,
        description="Optional explicit temperature unit (e.g. '°C', '°F').",
    )
    reason: str | None = Field(
        default=None,
        description="Optional human-readable reason for climate setpoint actuation.",
    )
    expected_grid_origin: float | None = Field(
        default=None,
        description="Trusted server-configured grid origin bound into the execution input and approval digest.",
    )
    expected_grid_origin_unit: str | None = Field(
        default=None,
        description="Trusted server-configured grid origin unit bound into the execution input and approval digest.",
    )

    @model_validator(mode="before")
    @classmethod
    def reject_untrusted_fields_and_nonfinites(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "grid_origin" in data:
                raise ValueError(
                    "Client-supplied 'grid_origin' is forbidden. Grid origins are server-side "
                    "operator configurations and cannot be supplied or overridden in actuation requests."
                )
            for field in ("target_temp_low", "target_temp_high"):
                if field in data:
                    val = data[field]
                    if isinstance(val, bool):
                        raise ValueError(f"'{field}' cannot be a boolean.")
                    if isinstance(val, str):
                        s = val.strip().lower()
                        if s in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity") or "e" in s:
                            try:
                                parsed = float(val)
                                if not math.isfinite(parsed):
                                    raise ValueError(f"'{field}' must be a finite number.")
                            except ValueError:
                                raise ValueError(f"'{field}' must be a valid finite number.")
        return data

    @model_validator(mode="after")
    def validate_preconditions(self) -> "HomeAssistantClimateDualSetpointActuationInput":
        validate_climate_dual_setpoint_actuation_preconditions(
            target_entity_id=self.target_entity_id,
            target_temp_low=self.target_temp_low,
            target_temp_high=self.target_temp_high,
            target_unit=self.target_unit,
        )
        return self


class HomeAssistantClimateDualSetpointActuationOutput(BaseModel):
    success: bool
    entity_id: str
    requested_temp_low: float
    requested_temp_high: float
    requested_unit: str | None = None
    reported_temp_low: float | None = None
    reported_temp_high: float | None = None
    reported_mode: str | None = None
    dispatch_status: str
    verification_status: str
    verification_details: dict[str, Any] = Field(default_factory=dict)
    message: str
    physical_device_connectivity_claimed: bool = False


class HomeAssistantClimateDualSetpointActuationCapability(BaseCapability):
    """Milestone P7.4.2.4: Actuate an explicitly allowlisted Home Assistant climate entity dual setpoints.

    Consequential action: Requires explicit human operator approval bound to SHA-256 digest.
    Risk Tier: HIGH.
    Retries: Strictly 0.
    Target: Strictly an exact entity ID in HOME_ASSISTANT_CLIMATE_ALLOWLIST.
    """

    metadata = CapabilityMetadata(
        capability_id="homeassistant.allowlisted_climate_dual_setpoint_actuate",
        version="1.0.0",
        name="Home Assistant Allowlisted Climate Dual-Setpoint Actuation",
        description=(
            "Actuate an explicitly configured and allowlisted Home Assistant climate entity to verified dual target temperature setpoints (low and high) in heat_cool mode. "
            "Requires explicit human approval, strictly bounds target entity to configuration, verifies decimal-safe step alignment against "
            "trusted server grid origin, requires active heat_cool operating mode, and requires independent read-after-write state verification."
        ),
        risk_tier=RiskTier.HIGH,
        required_permission="homeassistant:actuate",
        required_classification="INTERNAL",
        timeout_seconds=15.0,
        max_output_bytes=4096,
        idempotent=False,
        max_retries=0,
        consequential=True,
        preconditions=[
            "Home Assistant integration, physical actuation, climate awareness, and Stage D dual-setpoint climate actuation are explicitly enabled",
            "Target entity is explicitly present in HOME_ASSISTANT_CLIMATE_ALLOWLIST",
            "Target operating mode is already 'heat_cool'",
            "Entity advertises TARGET_TEMPERATURE_RANGE feature flag",
            "Both setpoints are within operating bounds and align with server-configured grid origin, with target_temp_low < target_temp_high",
            "Human operator approval ticket is valid and matches input digest",
        ],
        expected_effects=[
            "Dispatches at most one service call (climate.set_temperature with target_temp_low and target_temp_high)",
            "Independent read-only state check verifies reported target temperature range",
        ],
    )
    input_model = HomeAssistantClimateDualSetpointActuationInput
    output_model = HomeAssistantClimateDualSetpointActuationOutput

    def __init__(self, service: HomeAssistantClimateActuationService | None = None) -> None:
        self._service = service

    def _get_service(self) -> HomeAssistantClimateActuationService:
        if self._service:
            return self._service
        return HomeAssistantClimateActuationService()

    def prepare_input(self, input_data: dict[str, Any], db: Any = None) -> dict[str, Any]:
        """Enriches and binds the trusted server-configured climate grid origin and unit.

        Fails closed if caller attempts to forge, substitute, or tamper with grid origin.
        """
        data = dict(input_data)
        entity_id = data.get("target_entity_id")
        if not entity_id or not isinstance(entity_id, str):
            return data

        clean_id = entity_id.strip()

        effective_origin: float | None = None
        effective_unit: str | None = None
        try:
            current_allowlist = validate_climate_allowlist()
            origins_map = validate_climate_grid_origins(allowlist=current_allowlist)
            if clean_id in origins_map:
                effective_origin = origins_map[clean_id]["origin"]
                effective_unit = origins_map[clean_id]["unit"]
        except Exception:
            pass

        if "expected_grid_origin" in data and data["expected_grid_origin"] is not None:
            if data["expected_grid_origin"] != effective_origin:
                raise ValidationError(
                    "Caller-supplied expected_grid_origin does not match trusted server-configured grid origin."
                )
        if "expected_grid_origin_unit" in data and data["expected_grid_origin_unit"] is not None:
            if data["expected_grid_origin_unit"] != effective_unit:
                raise ValidationError(
                    "Caller-supplied expected_grid_origin_unit does not match trusted server-configured grid origin unit."
                )

        data["expected_grid_origin"] = effective_origin
        data["expected_grid_origin_unit"] = effective_unit
        return data

    async def execute(
        self, input_data: dict[str, Any], context: ExecutionContext
    ) -> ExecutionResult:
        target_entity_id = input_data.get("target_entity_id", "")
        target_temp_low = input_data.get("target_temp_low")
        target_temp_high = input_data.get("target_temp_high")
        target_unit = input_data.get("target_unit")

        service = self._get_service()
        validated_id = validate_climate_dual_setpoint_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_temp_low=target_temp_low,
            target_temp_high=target_temp_high,
            target_unit=target_unit,
        )

        try:
            dispatch_res = await service.dispatch_dual_setpoint_actuation(
                target_entity_id=validated_id,
                target_temp_low=float(target_temp_low),
                target_temp_high=float(target_temp_high),
                target_unit=target_unit,
                execution_id=context.execution_id,
            )
        except Exception as exc:
            return ExecutionResult(
                success=False,
                error_message=f"Climate dual-setpoint actuation dispatch rejected or failed: {str(exc)}",
                evidence={"dispatch_attempted": True, "error": str(exc)},
            )

        dispatch_status = dispatch_res.get("dispatch_status", "unknown")

        if dispatch_status == "blocked_precondition":
            reason = dispatch_res.get("reason", "Precondition could not be established.")
            output = HomeAssistantClimateDualSetpointActuationOutput(
                success=False,
                entity_id=validated_id,
                requested_temp_low=float(target_temp_low),
                requested_temp_high=float(target_temp_high),
                requested_unit=target_unit,
                reported_temp_low=dispatch_res.get("reported_temp_low"),
                reported_temp_high=dispatch_res.get("reported_temp_high"),
                reported_mode=dispatch_res.get("reported_mode"),
                dispatch_status="blocked_precondition",
                verification_status="blocked",
                verification_details={"reason": reason, "dispatch": dispatch_res},
                message=f"Climate entity '{validated_id}' dual-setpoint actuation blocked: {reason}",
                physical_device_connectivity_claimed=False,
            )
            return ExecutionResult(
                success=False,
                output_data=output.model_dump(),
                error_message=f"Climate dual-setpoint actuation dispatch blocked: {reason}",
                evidence={"dispatch": dispatch_res},
            )

        if dispatch_status == "already_satisfied":
            output = HomeAssistantClimateDualSetpointActuationOutput(
                success=True,
                entity_id=validated_id,
                requested_temp_low=float(target_temp_low),
                requested_temp_high=float(target_temp_high),
                requested_unit=target_unit,
                reported_temp_low=dispatch_res.get("reported_temp_low"),
                reported_temp_high=dispatch_res.get("reported_temp_high"),
                reported_mode=dispatch_res.get("reported_mode"),
                dispatch_status="already_satisfied",
                verification_status="pending",
                verification_details={},
                message=f"Climate entity '{validated_id}' already at requested target range [{target_temp_low}, {target_temp_high}]. Pending independent verification.",
                physical_device_connectivity_claimed=False,
            )
            return ExecutionResult(
                success=True,
                output_data=output.model_dump(),
                evidence={"dispatch": dispatch_res},
            )

        output = HomeAssistantClimateDualSetpointActuationOutput(
            success=True,
            entity_id=validated_id,
            requested_temp_low=float(target_temp_low),
            requested_temp_high=float(target_temp_high),
            requested_unit=target_unit,
            reported_temp_low=dispatch_res.get("reported_temp_low"),
            reported_temp_high=dispatch_res.get("reported_temp_high"),
            reported_mode=dispatch_res.get("reported_mode"),
            dispatch_status=dispatch_status,
            verification_status="pending",
            verification_details={},
            message=(
                f"Climate entity '{validated_id}' service dispatch '{dispatch_status}'. "
                "Pending independent verification."
            ),
            physical_device_connectivity_claimed=False,
        )

        return ExecutionResult(
            success=True,
            output_data=output.model_dump(),
            evidence={"dispatch": dispatch_res},
        )

    async def verify(
        self,
        input_data: dict[str, Any],
        output_data: dict[str, Any],
        evidence: dict[str, Any],
        context: ExecutionContext,
    ) -> VerificationResult:
        try:
            self.output_model.model_validate(output_data)

            if output_data.get("physical_device_connectivity_claimed") is True:
                return VerificationResult(
                    passed=False,
                    reason="Capability erroneously claimed physical device connectivity.",
                )

            if output_data.get("dispatch_status") == "blocked_precondition":
                return VerificationResult(
                    passed=False,
                    reason="Capability dispatch was blocked at precondition check.",
                    details=output_data.get("verification_details", {}),
                )

            service = self._get_service()
            target_temp_low = input_data.get("target_temp_low")
            target_temp_high = input_data.get("target_temp_high")
            target_entity_id = input_data.get("target_entity_id")
            target_unit = input_data.get("target_unit")

            ver_res = await service.verify_dual_setpoint_state(
                target_entity_id=target_entity_id,
                expected_temp_low=float(target_temp_low),
                expected_temp_high=float(target_temp_high),
                target_unit=target_unit,
            )

            output_data["verification_status"] = "verified" if ver_res.passed else "failed"
            output_data["reported_temp_low"] = ver_res.details.get("reported_temp_low")
            output_data["reported_temp_high"] = ver_res.details.get("reported_temp_high")
            output_data["verification_details"] = ver_res.details
            output_data["success"] = ver_res.passed
            unit_str = f" {target_unit}" if target_unit else ""
            output_data["message"] = (
                f"Climate entity '{output_data['entity_id']}' verified at target range [{target_temp_low}, {target_temp_high}]{unit_str}."
                if ver_res.passed
                else f"Climate entity '{output_data['entity_id']}' dual-setpoint actuation verification failed: {ver_res.reason}"
            )

            if not ver_res.passed:
                return VerificationResult(
                    passed=False,
                    reason=ver_res.reason,
                    details=ver_res.details,
                )

            return VerificationResult(
                passed=True,
                details=ver_res.details,
            )
        except Exception as exc:
            return VerificationResult(
                passed=False,
                reason=f"Independent verifier failed schema or semantic check: {str(exc)}",
                details={"error": str(exc)},
            )


class HomeAssistantClimateModeActuationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_entity_id: str = Field(
        description="Exact climate entity ID in the Stage D climate and mode allowlists."
    )
    target_hvac_mode: str = Field(
        description="Explicit target HVAC operating mode permitted by server allowlist and advertised by entity."
    )
    reason: str | None = Field(
        default=None,
        description="Optional human-readable reason for HVAC mode actuation.",
    )
    bound_capability_id: str = Field(
        description="Server-bound capability ID for approval digest binding.",
    )
    bound_capability_version: str = Field(
        description="Server-bound capability version for approval digest binding.",
    )
    expected_mode_allowlist_digest: str = Field(
        description=(
            "Trusted server-configured mode allowlist digest bound into the execution input and approval digest."
        ),
    )
    expected_current_hvac_mode: str = Field(
        description="Server-observed current HVAC mode bound into the execution input and approval digest.",
    )
    expected_hvac_modes: list[str] = Field(
        description="Server-observed advertised hvac_modes bound into the execution input and approval digest.",
    )

    @model_validator(mode="before")
    @classmethod
    def reject_untrusted_mode_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            forbidden = {
                "allowlist",
                "mode_allowlist",
                "permitted_modes",
                "hvac_modes",
                "available_modes",
                "current_hvac_mode",
                "service",
                "service_name",
                "payload",
                "permission",
                "permissions",
                "approver",
                "input_digest",
                "digest",
                "trusted",
                "_trusted",
                "provenance",
            }
            present = forbidden.intersection(data.keys())
            if present:
                raise ValueError(
                    f"Caller-supplied untrusted field(s) {sorted(present)} are forbidden."
                )
        return data

    @model_validator(mode="after")
    def validate_preconditions(self) -> "HomeAssistantClimateModeActuationInput":
        _, clean_target = validate_climate_mode_actuation_preconditions(
            target_entity_id=self.target_entity_id,
            target_hvac_mode=self.target_hvac_mode,
        )
        if self.bound_capability_id != "homeassistant.allowlisted_climate_mode_actuate":
            raise ValidationError("Invalid bound_capability_id in mode actuation input.")
        if self.bound_capability_version != "1.0.0":
            raise ValidationError("Invalid bound_capability_version in mode actuation input.")
        if not isinstance(self.expected_mode_allowlist_digest, str) or len(self.expected_mode_allowlist_digest) != 64:
            raise ValidationError("Invalid expected_mode_allowlist_digest in mode actuation input.")
        clean_current = validate_hvac_mode_value(
            self.expected_current_hvac_mode,
            field_name="expected_current_hvac_mode",
        )
        if clean_current.lower() in ("unavailable", "unreachable", "unknown"):
            raise ValidationError(
                f"expected_current_hvac_mode '{clean_current}' is not a trustworthy operating mode."
            )
        validated_modes = validate_observed_hvac_modes(self.expected_hvac_modes)
        if clean_current not in validated_modes:
            raise ValidationError(
                f"expected_current_hvac_mode '{clean_current}' is not in expected_hvac_modes ({validated_modes})."
            )
        if clean_target not in validated_modes:
            raise ValidationError(
                f"target_hvac_mode '{clean_target}' is not in expected_hvac_modes ({validated_modes})."
            )
        return self


class HomeAssistantClimateModeActuationOutput(BaseModel):
    success: bool
    entity_id: str
    requested_hvac_mode: str
    reported_hvac_mode: str | None = None
    dispatch_status: str
    verification_status: str
    verification_details: dict[str, Any] = Field(default_factory=dict)
    message: str
    physical_device_connectivity_claimed: bool = False


class HomeAssistantClimateModeActuationCapability(BaseCapability):
    """Milestone P7.4.2.5: Actuate an explicitly allowlisted Home Assistant climate entity HVAC mode.

    Consequential action: Requires explicit human operator approval bound to SHA-256 digest.
    Risk Tier: HIGH.
    Retries: Strictly 0.
    Target: Strictly an exact entity ID in HOME_ASSISTANT_CLIMATE_ALLOWLIST and HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST.
    """

    metadata = CapabilityMetadata(
        capability_id="homeassistant.allowlisted_climate_mode_actuate",
        version="1.0.0",
        name="Home Assistant Allowlisted Climate HVAC Mode Actuation",
        description=(
            "Actuate an explicitly configured and allowlisted Home Assistant climate entity to a permitted HVAC "
            "operating mode using climate.set_hvac_mode. Requires explicit human approval, strictly bounds target "
            "entity and mode to server configuration, validates against freshly observed hvac_modes, and requires "
            "independent read-after-write state verification."
        ),
        risk_tier=RiskTier.HIGH,
        required_permission="homeassistant:actuate",
        required_classification="INTERNAL",
        timeout_seconds=15.0,
        max_output_bytes=4096,
        idempotent=False,
        max_retries=0,
        consequential=True,
        preconditions=[
            (
                "Home Assistant integration, physical actuation, climate awareness, climate actuation, "
                "and climate mode actuation are explicitly enabled"
            ),
            (
                "Target entity is explicitly present in HOME_ASSISTANT_CLIMATE_ALLOWLIST "
                "and HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST"
            ),
            "Target HVAC mode is permitted by server-side mode allowlist and advertised in entity hvac_modes",
            "Human operator approval ticket is valid and matches input digest",
        ],
        expected_effects=[
            "Dispatches at most one service call (climate.set_hvac_mode)",
            "Independent read-only state check verifies reported HVAC mode",
        ],
    )
    input_model = HomeAssistantClimateModeActuationInput
    output_model = HomeAssistantClimateModeActuationOutput

    def __init__(self, service: HomeAssistantClimateActuationService | None = None) -> None:
        self._service = service

    def _get_service(self) -> HomeAssistantClimateActuationService:
        if self._service:
            return self._service
        return HomeAssistantClimateActuationService()

    def prepare_input(self, input_data: dict[str, Any], db: Any = None) -> dict[str, Any]:
        """Enrich and bind trusted server-side capability metadata, mode allowlist digest,
        and authoritative server-observed HVAC mode snapshot.

        Fails closed if caller attempts to supply, forge, omit, or null out server-bound fields,
        or if invoked outside the dedicated server-side proposal path.
        """
        data = dict(input_data)

        server_bound_fields = (
            "expected_current_hvac_mode",
            "expected_hvac_modes",
            "expected_mode_allowlist_digest",
            "bound_capability_id",
            "bound_capability_version",
        )
        supplied_server_fields = [k for k in server_bound_fields if k in data]
        if supplied_server_fields:
            raise ValidationError(
                f"Caller-supplied server-bound field(s) {supplied_server_fields} are forbidden. "
                "Observation snapshots must come exclusively from authoritative server-side inspection."
            )

        entity_id = data.get("target_entity_id")
        target_mode = data.get("target_hvac_mode")
        clean_id, clean_mode = validate_climate_mode_actuation_preconditions(
            target_entity_id=entity_id,
            target_hvac_mode=target_mode,
        )

        snapshot = get_trusted_climate_mode_snapshot()
        if snapshot is None:
            raise ValidationError(
                "Authoritative server-side HVAC observation snapshot is required. "
                "Use the dedicated climate mode proposal endpoint instead of generic or direct submission."
            )
        if snapshot.entity_id != clean_id or snapshot.target_hvac_mode != clean_mode:
            raise ValidationError(
                "Server-bound HVAC observation snapshot does not match target_entity_id or target_hvac_mode."
            )

        climate_allowlist = validate_climate_allowlist()
        mode_allowlist = validate_climate_mode_allowlist(allowlist=climate_allowlist)
        if clean_id not in mode_allowlist:
            raise ValidationError(
                f"Target entity '{clean_id}' is not in HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST."
            )
        allowlist_digest = compute_climate_mode_allowlist_digest(clean_id, mode_allowlist[clean_id])

        data["bound_capability_id"] = self.metadata.capability_id
        data["bound_capability_version"] = self.metadata.version
        data["expected_mode_allowlist_digest"] = allowlist_digest
        data["expected_current_hvac_mode"] = snapshot.current_hvac_mode
        data["expected_hvac_modes"] = list(snapshot.hvac_modes)
        return data

    async def execute(
        self, input_data: dict[str, Any], context: ExecutionContext
    ) -> ExecutionResult:
        validated_input = self.input_model.model_validate(input_data)
        target_entity_id = validated_input.target_entity_id
        target_hvac_mode = validated_input.target_hvac_mode
        expected_current_hvac_mode = validated_input.expected_current_hvac_mode
        expected_hvac_modes = validated_input.expected_hvac_modes

        service = self._get_service()
        validated_id, validated_mode = validate_climate_mode_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_hvac_mode=target_hvac_mode,
        )

        try:
            dispatch_res = await service.dispatch_mode_actuation(
                target_entity_id=validated_id,
                target_hvac_mode=validated_mode,
                execution_id=context.execution_id,
                expected_current_hvac_mode=expected_current_hvac_mode,
                expected_hvac_modes=expected_hvac_modes,
                execution_deadline=context.deadline_monotonic,
            )
        except Exception as exc:
            return ExecutionResult(
                success=False,
                error_message=f"Climate HVAC mode actuation dispatch rejected or failed: {str(exc)}",
                evidence={"dispatch_attempted": True, "error": str(exc)},
            )

        dispatch_status = dispatch_res.get("dispatch_status", "unknown")

        if dispatch_status == "blocked_precondition":
            reason = dispatch_res.get("reason", "Precondition could not be established.")
            output = HomeAssistantClimateModeActuationOutput(
                success=False,
                entity_id=validated_id,
                requested_hvac_mode=validated_mode,
                reported_hvac_mode=dispatch_res.get("reported_hvac_mode"),
                dispatch_status="blocked_precondition",
                verification_status="blocked",
                verification_details={"reason": reason, "dispatch": dispatch_res},
                message=f"Climate entity '{validated_id}' HVAC mode actuation blocked: {reason}",
                physical_device_connectivity_claimed=False,
            )
            return ExecutionResult(
                success=False,
                output_data=output.model_dump(),
                error_message=f"Climate HVAC mode actuation dispatch blocked: {reason}",
                evidence={"dispatch": dispatch_res},
            )

        if dispatch_status == "already_satisfied":
            output = HomeAssistantClimateModeActuationOutput(
                success=True,
                entity_id=validated_id,
                requested_hvac_mode=validated_mode,
                reported_hvac_mode=dispatch_res.get("reported_hvac_mode"),
                dispatch_status="already_satisfied",
                verification_status="pending",
                verification_details={},
                message=(
                    f"Climate entity '{validated_id}' already in HVAC mode '{validated_mode}'. "
                    "Pending independent verification."
                ),
                physical_device_connectivity_claimed=False,
            )
            return ExecutionResult(
                success=True,
                output_data=output.model_dump(),
                evidence={"dispatch": dispatch_res},
            )

        output = HomeAssistantClimateModeActuationOutput(
            success=dispatch_status == "accepted",
            entity_id=validated_id,
            requested_hvac_mode=validated_mode,
            reported_hvac_mode=dispatch_res.get("reported_hvac_mode"),
            dispatch_status=dispatch_status,
            verification_status="pending",
            verification_details={},
            message=(
                f"Climate entity '{validated_id}' service dispatch '{dispatch_status}'. "
                "Pending independent verification."
            ),
            physical_device_connectivity_claimed=False,
        )

        return ExecutionResult(
            success=True,
            output_data=output.model_dump(),
            evidence={"dispatch": dispatch_res},
        )

    async def verify(
        self,
        input_data: dict[str, Any],
        output_data: dict[str, Any],
        evidence: dict[str, Any],
        context: ExecutionContext,
    ) -> VerificationResult:
        try:
            self.output_model.model_validate(output_data)

            if output_data.get("physical_device_connectivity_claimed") is True:
                return VerificationResult(
                    passed=False,
                    reason="Capability erroneously claimed physical device connectivity.",
                )

            if output_data.get("dispatch_status") == "blocked_precondition":
                return VerificationResult(
                    passed=False,
                    reason="Capability dispatch was blocked at precondition check.",
                    details=output_data.get("verification_details", {}),
                )

            service = self._get_service()
            target_entity_id = input_data.get("target_entity_id")
            target_hvac_mode = input_data.get("target_hvac_mode")

            ver_res = await service.verify_mode_state(
                target_entity_id=target_entity_id,
                expected_hvac_mode=target_hvac_mode,
            )

            output_data["verification_status"] = "verified" if ver_res.passed else "failed"
            output_data["reported_hvac_mode"] = ver_res.details.get("reported_hvac_mode")
            output_data["verification_details"] = ver_res.details
            output_data["success"] = ver_res.passed
            if output_data.get("dispatch_status") == "timeout_uncertain" and not ver_res.passed:
                output_data["message"] = (
                    f"Climate entity '{output_data['entity_id']}' HVAC mode dispatch timed out (uncertain outcome) "
                    f"and independent verification failed: {ver_res.reason}"
                )
            else:
                output_data["message"] = (
                    f"Climate entity '{output_data['entity_id']}' verified in HVAC mode '{target_hvac_mode}'."
                    if ver_res.passed
                    else (
                        f"Climate entity '{output_data['entity_id']}' HVAC mode actuation "
                        f"verification failed: {ver_res.reason}"
                    )
                )

            if not ver_res.passed:
                return VerificationResult(
                    passed=False,
                    reason=ver_res.reason,
                    details=ver_res.details,
                )

            return VerificationResult(
                passed=True,
                details=ver_res.details,
            )
        except Exception as exc:
            return VerificationResult(
                passed=False,
                reason=f"Independent verifier failed schema or semantic check: {str(exc)}",
                details={"error": str(exc)},
            )



class HomeAssistantClimateFanModeActuationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_entity_id: str = Field(
        description="Exact climate entity ID in the Stage D climate and fan-mode allowlists."
    )
    target_fan_mode: str = Field(
        description="Explicit target fan mode permitted by server allowlist and advertised by entity."
    )
    reason: str | None = Field(
        default=None,
        description="Optional human-readable reason for climate fan-mode actuation.",
    )
    bound_capability_id: str = Field(
        description="Server-bound capability ID for approval digest binding.",
    )
    bound_capability_version: str = Field(
        description="Server-bound capability version for approval digest binding.",
    )
    expected_fan_mode_allowlist_digest: str = Field(
        description=(
            "Trusted server-configured fan-mode allowlist digest bound into the execution input and approval digest."
        ),
    )
    expected_current_fan_mode: str = Field(
        description="Server-observed current fan_mode bound into the execution input and approval digest.",
    )
    expected_fan_modes: list[str] = Field(
        description="Server-observed advertised fan_modes bound into the execution input and approval digest.",
    )
    expected_supported_features: int = Field(
        description="Server-observed supported_features bitmask bound into the execution input and approval digest.",
    )

    @model_validator(mode="before")
    @classmethod
    def reject_untrusted_fan_mode_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            forbidden = {
                "allowlist",
                "fan_mode_allowlist",
                "mode_allowlist",
                "permitted_modes",
                "permitted_fan_modes",
                "fan_modes",
                "available_modes",
                "current_fan_mode",
                "fan_mode",
                "supported_features",
                "service",
                "service_name",
                "payload",
                "permission",
                "permissions",
                "approver",
                "input_digest",
                "digest",
                "trusted",
                "_trusted",
                "provenance",
            }
            present = forbidden.intersection(data.keys())
            if present:
                raise ValueError(
                    f"Caller-supplied untrusted field(s) {sorted(present)} are forbidden."
                )
        return data

    @model_validator(mode="after")
    def validate_preconditions(self) -> "HomeAssistantClimateFanModeActuationInput":
        _, clean_target = validate_climate_fan_mode_actuation_preconditions(
            target_entity_id=self.target_entity_id,
            target_fan_mode=self.target_fan_mode,
        )
        if self.bound_capability_id != "homeassistant.allowlisted_climate_fan_mode_actuate":
            raise ValidationError("Invalid bound_capability_id in fan-mode actuation input.")
        if self.bound_capability_version != "1.0.0":
            raise ValidationError("Invalid bound_capability_version in fan-mode actuation input.")
        if (
            not isinstance(self.expected_fan_mode_allowlist_digest, str)
            or len(self.expected_fan_mode_allowlist_digest) != 64
        ):
            raise ValidationError("Invalid expected_fan_mode_allowlist_digest in fan-mode actuation input.")
        clean_current = validate_fan_mode_value(
            self.expected_current_fan_mode,
            field_name="expected_current_fan_mode",
        )
        if clean_current.lower() in ("unavailable", "unreachable", "unknown"):
            raise ValidationError(
                f"expected_current_fan_mode '{clean_current}' is not a trustworthy fan mode."
            )
        validated_modes = validate_observed_fan_modes(self.expected_fan_modes)
        validated_features = validate_fan_mode_supported_features(self.expected_supported_features)
        if (validated_features & HA_CLIMATE_FEATURE_FAN_MODE) == 0:
            raise ValidationError(
                f"expected_supported_features ({validated_features}) must advertise "
                f"ClimateEntityFeature.FAN_MODE ({HA_CLIMATE_FEATURE_FAN_MODE})."
            )
        if clean_current not in validated_modes:
            raise ValidationError(
                f"expected_current_fan_mode '{clean_current}' is not in expected_fan_modes ({validated_modes})."
            )
        if clean_target not in validated_modes:
            raise ValidationError(
                f"target_fan_mode '{clean_target}' is not in expected_fan_modes ({validated_modes})."
            )
        return self


class HomeAssistantClimateFanModeActuationOutput(BaseModel):
    success: bool
    entity_id: str
    requested_fan_mode: str
    reported_fan_mode: str | None = None
    dispatch_status: str
    verification_status: str
    verification_details: dict[str, Any] = Field(default_factory=dict)
    message: str
    physical_device_connectivity_claimed: bool = False


class HomeAssistantClimateFanModeActuationCapability(BaseCapability):
    """Milestone P7.4.2.6: Actuate an explicitly allowlisted Home Assistant climate entity fan mode.

    Consequential action: Requires explicit human operator approval bound to SHA-256 digest.
    Risk Tier: HIGH.
    Retries: Strictly 0.
    Target: Strictly an exact entity ID in HOME_ASSISTANT_CLIMATE_ALLOWLIST and
    HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST.
    """

    metadata = CapabilityMetadata(
        capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
        version="1.0.0",
        name="Home Assistant Allowlisted Climate Fan Mode Actuation",
        description=(
            "Actuate an explicitly configured and allowlisted Home Assistant climate entity to a permitted fan mode "
            "using climate.set_fan_mode. Requires explicit human approval, strictly bounds target entity and fan mode "
            "to server configuration, validates against freshly observed fan_modes and ClimateEntityFeature.FAN_MODE, "
            "and requires independent read-after-write state verification."
        ),
        risk_tier=RiskTier.HIGH,
        required_permission="homeassistant:actuate",
        required_classification="INTERNAL",
        timeout_seconds=15.0,
        max_output_bytes=4096,
        idempotent=False,
        max_retries=0,
        consequential=True,
        preconditions=[
            (
                "Home Assistant integration, physical actuation, climate awareness, climate actuation, "
                "and climate fan-mode actuation are explicitly enabled"
            ),
            (
                "Target entity is explicitly present in HOME_ASSISTANT_CLIMATE_ALLOWLIST "
                "and HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST"
            ),
            "Entity advertises ClimateEntityFeature.FAN_MODE (bit 8) and target fan_mode in fan_modes",
            "Human operator approval ticket is valid and matches input digest",
        ],
        expected_effects=[
            "Dispatches at most one service call (climate.set_fan_mode)",
            "Independent read-only state check verifies reported fan_mode",
        ],
    )
    input_model = HomeAssistantClimateFanModeActuationInput
    output_model = HomeAssistantClimateFanModeActuationOutput

    def __init__(self, service: HomeAssistantClimateActuationService | None = None) -> None:
        self._service = service

    def _get_service(self) -> HomeAssistantClimateActuationService:
        if self._service:
            return self._service
        return HomeAssistantClimateActuationService()

    def prepare_input(self, input_data: dict[str, Any], db: Any = None) -> dict[str, Any]:
        """Enrich and bind trusted server-side capability metadata, fan-mode allowlist digest,
        and authoritative server-observed fan-mode snapshot.

        Fails closed if caller attempts to supply, forge, omit, or null out server-bound fields,
        or if invoked outside the dedicated server-side proposal path.
        """
        data = dict(input_data)

        server_bound_fields = (
            "expected_current_fan_mode",
            "expected_fan_modes",
            "expected_supported_features",
            "expected_fan_mode_allowlist_digest",
            "bound_capability_id",
            "bound_capability_version",
        )
        supplied_server_fields = [k for k in server_bound_fields if k in data]
        if supplied_server_fields:
            raise ValidationError(
                f"Caller-supplied server-bound field(s) {supplied_server_fields} are forbidden. "
                "Observation snapshots must come exclusively from authoritative server-side inspection."
            )

        entity_id = data.get("target_entity_id")
        target_mode = data.get("target_fan_mode")
        clean_id, clean_mode = validate_climate_fan_mode_actuation_preconditions(
            target_entity_id=entity_id,
            target_fan_mode=target_mode,
        )

        snapshot = get_trusted_climate_fan_mode_snapshot()
        if snapshot is None:
            raise ValidationError(
                "Authoritative server-side climate fan-mode observation snapshot is required. "
                "Use the dedicated climate fan-mode proposal endpoint instead of generic or direct submission."
            )
        if snapshot.entity_id != clean_id or snapshot.target_fan_mode != clean_mode:
            raise ValidationError(
                "Server-bound climate fan-mode observation snapshot does not match target_entity_id or target_fan_mode."
            )

        climate_allowlist = validate_climate_allowlist()
        fan_mode_allowlist = validate_climate_fan_mode_allowlist(allowlist=climate_allowlist)
        if clean_id not in fan_mode_allowlist:
            raise ValidationError(
                f"Target entity '{clean_id}' is not in HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST."
            )
        allowlist_digest = compute_climate_fan_mode_allowlist_digest(clean_id, fan_mode_allowlist[clean_id])

        data["bound_capability_id"] = self.metadata.capability_id
        data["bound_capability_version"] = self.metadata.version
        data["expected_fan_mode_allowlist_digest"] = allowlist_digest
        data["expected_current_fan_mode"] = snapshot.current_fan_mode
        data["expected_fan_modes"] = list(snapshot.fan_modes)
        data["expected_supported_features"] = snapshot.supported_features
        return data

    async def execute(
        self, input_data: dict[str, Any], context: ExecutionContext
    ) -> ExecutionResult:
        validated_input = self.input_model.model_validate(input_data)
        target_entity_id = validated_input.target_entity_id
        target_fan_mode = validated_input.target_fan_mode
        expected_current_fan_mode = validated_input.expected_current_fan_mode
        expected_fan_modes = validated_input.expected_fan_modes
        expected_supported_features = validated_input.expected_supported_features
        expected_fan_mode_allowlist_digest = validated_input.expected_fan_mode_allowlist_digest

        service = self._get_service()
        validated_id, validated_mode = validate_climate_fan_mode_actuation_preconditions(
            target_entity_id=target_entity_id,
            target_fan_mode=target_fan_mode,
        )

        # Pre-dispatch worst-case output envelope check: fail closed before any POST if
        # the serialized output cannot fit within max_output_bytes.
        worst_case_output = HomeAssistantClimateFanModeActuationOutput(
            success=False,
            entity_id=validated_id,
            requested_fan_mode=validated_mode,
            reported_fan_mode=validated_mode,
            dispatch_status="timeout_uncertain",
            verification_status="failed",
            verification_details={
                "entity_id": validated_id,
                "expected_fan_mode": validated_mode,
                "reported_fan_mode": validated_mode,
                "reason": "Independent verification failed: " + ("x" * 200),
            },
            message=(
                f"Climate entity '{validated_id}' fan-mode dispatch timed out (uncertain outcome) "
                "and independent verification failed: " + ("x" * 200)
            ),
            physical_device_connectivity_claimed=False,
        ).model_dump()
        worst_case_bytes = len(json.dumps(worst_case_output).encode("utf-8"))
        if worst_case_bytes > self.metadata.max_output_bytes:
            return ExecutionResult(
                success=False,
                error_message=(
                    f"Projected fan-mode output envelope ({worst_case_bytes} bytes) exceeds "
                    f"max_output_bytes ({self.metadata.max_output_bytes}); aborting before dispatch."
                ),
                evidence={"dispatch_attempted": False, "projected_output_bytes": worst_case_bytes},
            )

        try:
            dispatch_res = await service.dispatch_fan_mode_actuation(
                target_entity_id=validated_id,
                target_fan_mode=validated_mode,
                execution_id=context.execution_id,
                expected_current_fan_mode=expected_current_fan_mode,
                expected_fan_modes=expected_fan_modes,
                expected_supported_features=expected_supported_features,
                expected_fan_mode_allowlist_digest=expected_fan_mode_allowlist_digest,
                execution_deadline=context.deadline_monotonic,
                db=context.db,
                release_lock_on_accept=False,
            )
        except Exception as exc:
            return ExecutionResult(
                success=False,
                error_message=f"Climate fan-mode actuation dispatch rejected or failed: {str(exc)}",
                evidence={"dispatch_attempted": True, "error": str(exc)},
            )

        dispatch_status = dispatch_res.get("dispatch_status", "unknown")

        if dispatch_status == "blocked_precondition":
            reason = str(dispatch_res.get("reason", "Precondition could not be established."))[:512]
            bounded_dispatch = {
                k: v for k, v in dispatch_res.items() if k != "fan_modes"
            }
            output_dict = HomeAssistantClimateFanModeActuationOutput(
                success=False,
                entity_id=validated_id,
                requested_fan_mode=validated_mode,
                reported_fan_mode=dispatch_res.get("reported_fan_mode"),
                dispatch_status="blocked_precondition",
                verification_status="blocked",
                verification_details={"reason": reason, "dispatch": bounded_dispatch},
                message=f"Climate entity '{validated_id}' fan-mode actuation blocked: {reason}"[:512],
                physical_device_connectivity_claimed=False,
            ).model_dump()
            if len(json.dumps(output_dict).encode("utf-8")) > self.metadata.max_output_bytes:
                output_dict["verification_details"] = {"reason": reason[:256], "truncated": True}
            return ExecutionResult(
                success=False,
                output_data=output_dict,
                error_message=f"Climate fan-mode actuation dispatch blocked: {reason}",
                evidence={"dispatch": dispatch_res},
            )

        if dispatch_status == "already_satisfied":
            output = HomeAssistantClimateFanModeActuationOutput(
                success=True,
                entity_id=validated_id,
                requested_fan_mode=validated_mode,
                reported_fan_mode=dispatch_res.get("reported_fan_mode"),
                dispatch_status="already_satisfied",
                verification_status="pending",
                verification_details={},
                message=(
                    f"Climate entity '{validated_id}' already in fan mode '{validated_mode}'. "
                    "Pending independent verification."
                ),
                physical_device_connectivity_claimed=False,
            )
            return ExecutionResult(
                success=True,
                output_data=output.model_dump(),
                evidence={"dispatch": dispatch_res},
            )

        output = HomeAssistantClimateFanModeActuationOutput(
            success=dispatch_status == "accepted",
            entity_id=validated_id,
            requested_fan_mode=validated_mode,
            reported_fan_mode=dispatch_res.get("reported_fan_mode"),
            dispatch_status=dispatch_status,
            verification_status="pending",
            verification_details={},
            message=(
                f"Climate entity '{validated_id}' service dispatch '{dispatch_status}'. "
                "Pending independent verification."
            ),
            physical_device_connectivity_claimed=False,
        )

        return ExecutionResult(
            success=True,
            output_data=output.model_dump(),
            evidence={"dispatch": dispatch_res},
        )

    async def verify(
        self,
        input_data: dict[str, Any],
        output_data: dict[str, Any],
        evidence: dict[str, Any],
        context: ExecutionContext,
    ) -> VerificationResult:
        lock_token = (evidence or {}).get("dispatch", {}).get("lock_token")
        dispatch_status = output_data.get("dispatch_status")
        entity_id_for_lock = output_data.get("entity_id") or input_data.get("target_entity_id")

        def _cleanup_lock(passed: bool) -> None:
            if context.db is None or not entity_id_for_lock:
                return
            try:
                from pico.repositories.ha_dispatch_lock_repo import HomeAssistantDispatchLockRepository

                lock_repo = HomeAssistantDispatchLockRepository(context.db)
                if dispatch_status == "timeout_uncertain":
                    if passed and lock_token:
                        lock_repo.reconcile_uncertain_hold(
                            entity_id=entity_id_for_lock,
                            owner_token=lock_token,
                            busy_timeout_ms=1000,
                        )
                    # When verification fails after timeout_uncertain, keep uncertain_hold fail-closed.
                elif lock_token:
                    lock_repo.release_lock(
                        entity_id=entity_id_for_lock,
                        owner_token=lock_token,
                        busy_timeout_ms=1000,
                    )
            except Exception as cleanup_exc:
                try:
                    context.db.rollback()
                except Exception:
                    pass
                output_data.setdefault("verification_details", {})
                if isinstance(output_data["verification_details"], dict):
                    output_data["verification_details"]["lock_cleanup_error"] = str(cleanup_exc)[:128]

        try:
            self.output_model.model_validate(output_data)

            if output_data.get("physical_device_connectivity_claimed") is True:
                _cleanup_lock(False)
                return VerificationResult(
                    passed=False,
                    reason="Capability erroneously claimed physical device connectivity.",
                )

            if dispatch_status == "blocked_precondition":
                _cleanup_lock(False)
                return VerificationResult(
                    passed=False,
                    reason="Capability dispatch was blocked at precondition check.",
                    details=output_data.get("verification_details", {}),
                )

            service = self._get_service()
            target_entity_id = input_data.get("target_entity_id")
            target_fan_mode = input_data.get("target_fan_mode")

            ver_res = await service.verify_fan_mode_state(
                target_entity_id=target_entity_id,
                expected_fan_mode=target_fan_mode,
            )

            output_data["verification_status"] = "verified" if ver_res.passed else "failed"
            output_data["reported_fan_mode"] = ver_res.details.get("reported_fan_mode")
            output_data["verification_details"] = ver_res.details
            output_data["success"] = ver_res.passed
            if dispatch_status == "timeout_uncertain" and not ver_res.passed:
                output_data["message"] = (
                    f"Climate entity '{output_data['entity_id']}' fan-mode dispatch timed out (uncertain outcome) "
                    f"and independent verification failed: {ver_res.reason}"
                )
            else:
                output_data["message"] = (
                    f"Climate entity '{output_data['entity_id']}' verified in fan mode '{target_fan_mode}'."
                    if ver_res.passed
                    else (
                        f"Climate entity '{output_data['entity_id']}' fan-mode actuation "
                        f"verification failed: {ver_res.reason}"
                    )
                )

            _cleanup_lock(ver_res.passed)

            if len(json.dumps(output_data).encode("utf-8")) > self.metadata.max_output_bytes:
                output_data["verification_details"] = {
                    "reported_fan_mode": output_data.get("reported_fan_mode"),
                    "expected_fan_mode": target_fan_mode,
                    "truncated": True,
                }
                output_data["message"] = output_data["message"][:512]

            if not ver_res.passed:
                return VerificationResult(
                    passed=False,
                    reason=ver_res.reason,
                    details=ver_res.details,
                )

            return VerificationResult(
                passed=True,
                details=ver_res.details,
            )
        except Exception as exc:
            err_summary = str(exc)[:256]
            output_data["success"] = False
            output_data["verification_status"] = "failed"
            output_data["physical_device_connectivity_claimed"] = False
            output_data["verification_details"] = {
                "error": err_summary,
                "dispatch_status": dispatch_status,
            }
            output_data["message"] = (
                f"Climate entity '{output_data.get('entity_id', '')}' fan-mode verification failed: {err_summary}"
            )[:512]
            _cleanup_lock(False)
            return VerificationResult(
                passed=False,
                reason=f"Independent verifier failed schema or semantic check: {err_summary}",
                details={"error": err_summary},
            )
