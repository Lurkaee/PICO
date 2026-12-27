import asyncio
import concurrent.futures
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from pico.capabilities.base import RiskTier
from pico.capabilities.homeassistant.ha_actuation import (
    HomeAssistantClimateFanModeActuationCapability,
    HomeAssistantClimateFanModeActuationInput,
)
from pico.capabilities.registry import CapabilityRegistry, registry
from pico.core.config import settings
from pico.core.errors import AuthorizationError, ValidationError
from pico.db.base import Base
from pico.homeassistant.actuation import (
    HomeAssistantClimateActuationService,
    validate_climate_fan_mode_actuation_preconditions,
)
from pico.homeassistant.client import HomeAssistantClient
from pico.homeassistant.climate import (
    HA_CLIMATE_FEATURE_FAN_MODE,
    HomeAssistantClimateService,
    trusted_climate_fan_mode_snapshot,
    validate_climate_fan_mode_allowlist,
)
from pico.homeassistant.contracts import ClimateFanModePlan, HomeAssistantConnectionError
from pico.homeassistant.sanitizer import sanitize_entity_attributes
from pico.models.tool_execution import ToolExecution
from pico.repositories.ha_dispatch_lock_repo import HomeAssistantDispatchLockRepository
from pico.repositories.tool_execution_repo import ToolExecutionRepository
from pico.schemas.workflow import StepDefinition, WorkflowCreate
from pico.services.execution_engine import ToolExecutionEngine, compute_input_digest
from pico.workflow.synthesis_service import WorkflowSynthesisService
from pico.workflow.validator import validate_workflow_graph

TEST_CLIMATE_A = "climate.living_room_thermostat"
TEST_CLIMATE_B = "climate.bedroom_ac"
DEFAULT_CLIMATE_ALLOWLIST = [TEST_CLIMATE_A, TEST_CLIMATE_B]
DEFAULT_FAN_MODE_ALLOWLIST = {
    TEST_CLIMATE_A: ["auto", "low", "high", "whisper_quiet"],
    TEST_CLIMATE_B: ["auto", "turbo_boost"],
}
MOCK_BASE_URL = "http://127.0.0.1:8123"
MOCK_TOKEN = "valid_test_token_climate_fan_mode_actuation"
MOCK_APPROVAL_SECRET = "valid_climate_fan_mode_secret_token"


@pytest.fixture(autouse=True)
def configure_climate_fan_mode_actuation_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default fixture for P7.4.2.6 tests: HA enabled and fan-mode actuation configured."""
    monkeypatch.setattr(settings, "HOME_ASSISTANT_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_BASE_URL", MOCK_BASE_URL)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_ACCESS_TOKEN", MOCK_TOKEN)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_ACTUATION_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_ALLOWLIST", json.dumps(DEFAULT_CLIMATE_ALLOWLIST))
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST", json.dumps(DEFAULT_FAN_MODE_ALLOWLIST))
    monkeypatch.setattr(settings, "HOME_ASSISTANT_ACTUATION_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(settings, "APPROVAL_SECRET_TOKEN", MOCK_APPROVAL_SECRET)


def make_mock_climate_fan_mode_transport(
    initial_fan_mode: str = "low",
    fan_modes: Any = None,
    supported_features: Any = 9,
    hvac_state: str = "cool",
    post_status: int = 200,
    timeout_on_post: bool = False,
    request_error_on_post: bool = False,
    mutate_state_on_post: bool = True,
    override_post_verify_fan_mode: str | None = None,
    include_fan_modes_attr: bool = True,
    include_fan_mode_attr: bool = True,
    include_supported_features_attr: bool = True,
    entity_id: str = TEST_CLIMATE_A,
    not_found: bool = False,
    get_delay_seconds: float = 0.0,
) -> tuple[httpx.MockTransport, dict[str, Any]]:
    """Build an in-memory mock Home Assistant HTTP transport for climate fan-mode tests."""
    if fan_modes is None and include_fan_modes_attr:
        fan_modes = ["auto", "low", "medium", "high", "whisper_quiet"]

    attrs: dict[str, Any] = {
        "friendly_name": "Living Room Thermostat",
        "current_temperature": 21.5,
        "temperature": 22.0,
        "hvac_modes": ["heat", "cool", "off"],
    }
    if include_supported_features_attr:
        attrs["supported_features"] = supported_features
    if include_fan_modes_attr:
        attrs["fan_modes"] = fan_modes
    if include_fan_mode_attr:
        attrs["fan_mode"] = initial_fan_mode

    state_box: dict[str, Any] = {
        "entity_id": entity_id,
        "state": hvac_state,
        "attributes": attrs,
        "get_calls": [],
        "mutation_calls": [],
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/api/states/{entity_id}":
            if get_delay_seconds > 0:
                await asyncio.sleep(get_delay_seconds)
            state_box["get_calls"].append(str(request.url))
            if not_found:
                return httpx.Response(404, json={"message": "Entity not found."})
            return httpx.Response(
                200,
                json={
                    "entity_id": state_box["entity_id"],
                    "state": state_box["state"],
                    "attributes": dict(state_box["attributes"]),
                },
            )

        if request.method == "POST":
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            state_box["mutation_calls"].append(
                {
                    "url": str(request.url),
                    "path": request.url.path,
                    "body": body,
                }
            )
            if timeout_on_post:
                raise httpx.ReadTimeout("Simulated timeout waiting for HA fan-mode service call")
            if request_error_on_post:
                raise httpx.ConnectError("Simulated transport error on fan-mode dispatch")
            if post_status >= 400 or (300 <= post_status < 400):
                return httpx.Response(post_status, json={"message": f"HA status {post_status}"})
            if mutate_state_on_post and request.url.path == "/api/services/climate/set_fan_mode":
                state_box["attributes"]["fan_mode"] = override_post_verify_fan_mode or body.get(
                    "fan_mode", state_box["attributes"].get("fan_mode")
                )
            elif override_post_verify_fan_mode is not None:
                state_box["attributes"]["fan_mode"] = override_post_verify_fan_mode
            return httpx.Response(200, json=[])

        return httpx.Response(404, json={"message": "Not found"})

    return httpx.MockTransport(handler), state_box


# =====================================================================
# 1. Configuration & Gate Tests
# =====================================================================


def test_fan_mode_actuation_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """P7.4.2.6 settings default to disabled and empty allowlist even if env exports overrides."""
    from pico.core.config import Settings

    monkeypatch.setenv("HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED", "true")
    monkeypatch.setenv("HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST", '{"climate.x": ["high"]}')
    overridden = Settings(_env_file=None)
    assert overridden.HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED is True

    monkeypatch.delenv("HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED", raising=False)
    monkeypatch.delenv("HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST", raising=False)
    fresh = Settings(_env_file=None)
    assert fresh.HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED is False
    assert fresh.HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST == "{}"

    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED", False)
    with pytest.raises(AuthorizationError, match="HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED"):
        validate_climate_fan_mode_actuation_preconditions(TEST_CLIMATE_A, "high")


@pytest.mark.parametrize(
    "gate_name",
    [
        "HOME_ASSISTANT_ENABLED",
        "HOME_ASSISTANT_ACCESS_TOKEN",
        "HOME_ASSISTANT_ACTUATION_ENABLED",
        "HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED",
        "HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED",
        "HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED",
        "APPROVAL_SECRET_TOKEN",
    ],
)
def test_each_independent_safety_gate_blocks_fan_mode_actuation(
    monkeypatch: pytest.MonkeyPatch, gate_name: str
) -> None:
    """Disabling any parent or dedicated gate fails closed with AuthorizationError."""
    if gate_name in ("HOME_ASSISTANT_ACCESS_TOKEN", "APPROVAL_SECRET_TOKEN"):
        monkeypatch.setattr(settings, gate_name, "")
    else:
        monkeypatch.setattr(settings, gate_name, False)

    with pytest.raises(AuthorizationError):
        validate_climate_fan_mode_actuation_preconditions(TEST_CLIMATE_A, "high")


@pytest.mark.parametrize(
    "bad_config",
    [
        "",
        "{}",
        "not json",
        '["climate.living_room_thermostat"]',
        '{"climate.living_room_thermostat": []}',
        '{"climate.living_room_thermostat": "high"}',
        '{"climate.living_room_thermostat": ["high", "high"]}',
        '{"climate.living_room_thermostat": ["high", 123]}',
        '{"climate.living_room_thermostat": [" high"]}',
        '{"climate.living_room_thermostat": ["high "]}',
        '{"climate.living_room_thermostat": ["high*"]}',
        '{"climate.living_room_thermostat": ["high\\tmode"]}',
        '{"climate.living_room_thermostat": ["high\\nmode"]}',
        '{"climate.living_room_thermostat": ["low"], "climate.living_room_thermostat": ["high"]}',
        '{"climate.*": ["high"]}',
        '{"light.living_room": ["high"]}',
        '{" climate.living_room_thermostat": ["high"]}',
    ],
)
def test_missing_or_malformed_fan_mode_allowlist_fails_closed(monkeypatch: pytest.MonkeyPatch, bad_config: str) -> None:
    """Malformed, duplicate, wildcard, whitespace, or wrong-domain fan-mode allowlists fail closed."""
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST", bad_config)
    with pytest.raises(ValidationError):
        validate_climate_fan_mode_allowlist()


def test_entity_in_fan_mode_allowlist_must_belong_to_climate_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """An entity in fan-mode allowlist that is absent from HOME_ASSISTANT_CLIMATE_ALLOWLIST is rejected."""
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_ALLOWLIST", json.dumps([TEST_CLIMATE_B]))
    with pytest.raises(ValidationError, match="HOME_ASSISTANT_CLIMATE_ALLOWLIST"):
        validate_climate_fan_mode_allowlist()


def test_entity_and_mode_not_in_allowlist_rejected() -> None:
    """Unlisted entity or unpermitted fan mode fails closed."""
    with pytest.raises(ValidationError, match="Stage D climate allowlist"):
        validate_climate_fan_mode_actuation_preconditions("climate.unlisted_unit", "high")
    with pytest.raises(ValidationError, match="not permitted"):
        validate_climate_fan_mode_actuation_preconditions(TEST_CLIMATE_A, "medium")


# =====================================================================
# 2. Read-Only Planning Tests
# =====================================================================


@pytest.mark.anyio
async def test_fan_mode_planner_ready_and_custom_mode_makes_zero_mutations() -> None:
    """Read-only planner accepts custom integration-defined fan modes regardless of HVAC mode and makes 0 POSTs."""
    transport, state_box = make_mock_climate_fan_mode_transport(
        initial_fan_mode="low",
        hvac_state="heat",
        fan_modes=["auto", "low", "high", "whisper_quiet"],
        supported_features=HA_CLIMATE_FEATURE_FAN_MODE,
    )
    async with httpx.AsyncClient(transport=transport) as http_client:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=http_client))
        plan = await svc.assess_fan_mode_feasibility(TEST_CLIMATE_A, "whisper_quiet")
        assert isinstance(plan, ClimateFanModePlan)
        assert plan.readiness_status == "ready"
        assert plan.is_feasible is True
        assert plan.is_mutation_needed is True
        assert plan.current_fan_mode == "low"
        assert plan.requested_fan_mode == "whisper_quiet"
        assert plan.supported_features == HA_CLIMATE_FEATURE_FAN_MODE
        assert plan.is_mutation_performed is False
        assert plan.physical_device_connectivity_claimed is False
        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kwargs", "expected_status"),
    [
        ({"initial_fan_mode": "high"}, "already_satisfied"),
        ({"supported_features": 1}, "unsupported_capability"),
        ({"supported_features": True}, "capability_unknown"),
        ({"include_supported_features_attr": False}, "capability_unknown"),
        ({"supported_features": -1}, "capability_unknown"),
        ({"fan_modes": []}, "metadata_invalid"),
        ({"fan_modes": ["low", "low"]}, "metadata_invalid"),
        ({"fan_modes": ["low", 123]}, "metadata_invalid"),
        ({"include_fan_modes_attr": False}, "metadata_invalid"),
        ({"include_fan_mode_attr": False}, "metadata_invalid"),
        ({"initial_fan_mode": "unavailable"}, "state_unavailable"),
        ({"initial_fan_mode": "unknown"}, "state_unknown"),
        ({"initial_fan_mode": "turbo_other"}, "metadata_invalid"),
        ({"not_found": True}, "state_unavailable"),
    ],
)
async def test_fan_mode_planner_distinguishes_all_readiness_outcomes(
    kwargs: dict[str, Any], expected_status: str
) -> None:
    """Planner accurately classifies already_satisfied, feature flags, invalid metadata, and unavailable states."""
    transport, state_box = make_mock_climate_fan_mode_transport(**kwargs)
    async with httpx.AsyncClient(transport=transport) as http_client:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=http_client))
        plan = await svc.assess_fan_mode_feasibility(TEST_CLIMATE_A, "high")
        assert plan.readiness_status == expected_status
        assert plan.is_mutation_performed is False
        assert plan.physical_device_connectivity_claimed is False
        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_fan_mode_planner_unsupported_and_disabled_outcomes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Planner reports fan_mode_not_permitted, fan_mode_unsupported, not_allowlisted, and disabled."""
    transport, state_box = make_mock_climate_fan_mode_transport(
        initial_fan_mode="low", fan_modes=["auto", "low", "whisper_quiet"]
    )
    async with httpx.AsyncClient(transport=transport) as http_client:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=http_client))
        p_not_perm = await svc.assess_fan_mode_feasibility(TEST_CLIMATE_A, "medium")
        assert p_not_perm.readiness_status == "fan_mode_not_permitted"
        assert p_not_perm.is_feasible is False

        p_unsupp = await svc.assess_fan_mode_feasibility(TEST_CLIMATE_A, "high")
        assert p_unsupp.readiness_status == "fan_mode_unsupported"
        assert p_unsupp.is_feasible is False

        p_unlisted = await svc.assess_fan_mode_feasibility("climate.other", "high")
        assert p_unlisted.readiness_status == "not_allowlisted"

        monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_FAN_MODE_ACTUATION_ENABLED", False)
        p_disabled = await svc.assess_fan_mode_feasibility(TEST_CLIMATE_A, "high")
        assert p_disabled.readiness_status == "disabled"
        assert len(state_box["mutation_calls"]) == 0


# =====================================================================
# 3. Capability, Schema, Approval & Isolation Tests
# =====================================================================


def test_fan_mode_capability_metadata_contract() -> None:
    """Verify HIGH risk, consequential=True, idempotent=False, max_retries=0, and homeassistant:actuate."""
    cap = HomeAssistantClimateFanModeActuationCapability()
    assert cap.metadata.capability_id == "homeassistant.allowlisted_climate_fan_mode_actuate"
    assert cap.metadata.risk_tier == RiskTier.HIGH
    assert cap.metadata.required_permission == "homeassistant:actuate"
    assert cap.metadata.consequential is True
    assert cap.metadata.idempotent is False
    assert cap.metadata.max_retries == 0
    assert registry.has("homeassistant.allowlisted_climate_fan_mode_actuate")


@pytest.mark.parametrize(
    ("untrusted_field", "untrusted_value"),
    [
        ("allowlist", [TEST_CLIMATE_A]),
        ("fan_mode_allowlist", {TEST_CLIMATE_A: ["high"]}),
        ("permitted_fan_modes", ["high"]),
        ("fan_modes", ["low", "high"]),
        ("available_fan_modes", ["low", "high"]),
        ("current_fan_mode", "low"),
        ("supported_features", 8),
        ("service", "climate.set_fan_mode"),
        ("service_name", "climate.set_fan_mode"),
        ("payload", {"fan_mode": "high"}),
        ("permission", "homeassistant:actuate"),
        ("permissions", ["homeassistant:actuate"]),
        ("approver", "admin"),
        ("input_digest", "deadbeef"),
        ("digest", "deadbeef"),
        ("extra_unknown_field", "anything"),
    ],
)
def test_fan_mode_input_schema_rejects_untrusted_caller_fields(untrusted_field: str, untrusted_value: Any) -> None:
    """Valid baseline payload + any single forbidden/unknown field fails closed naming that field."""
    baseline = {
        "target_entity_id": TEST_CLIMATE_A,
        "target_fan_mode": "high",
        "bound_capability_id": "homeassistant.allowlisted_climate_fan_mode_actuate",
        "bound_capability_version": "1.0.0",
        "expected_fan_mode_allowlist_digest": "a" * 64,
        "expected_current_fan_mode": "low",
        "expected_fan_modes": ["low", "high"],
        "expected_supported_features": 9,
    }
    # Sanity check baseline is valid
    HomeAssistantClimateFanModeActuationInput(**baseline)

    bad_payload = {**baseline, untrusted_field: untrusted_value}
    with pytest.raises(PydanticValidationError) as exc_info:
        HomeAssistantClimateFanModeActuationInput(**bad_payload)
    assert untrusted_field in str(exc_info.value)


def test_workflow_synthesis_excludes_and_validator_rejects_fan_mode_actuation(db_session: Session) -> None:
    """Workflow synthesis omits fan-mode capability and validator explicitly rejects it even with forged metadata."""
    synth = WorkflowSynthesisService(db_session, registry)
    prompt = synth._build_system_prompt()
    assert "homeassistant.allowlisted_climate_fan_mode_actuate" not in prompt

    wf = WorkflowCreate(
        name="Forbidden fan mode workflow",
        steps=[
            StepDefinition(
                step_key="step_1",
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                capability_version="1.0.0",
                input_template={
                    "target_entity_id": TEST_CLIMATE_A,
                    "target_fan_mode": "high",
                    "bound_capability_id": "homeassistant.allowlisted_climate_fan_mode_actuate",
                    "bound_capability_version": "1.0.0",
                    "expected_fan_mode_allowlist_digest": "a" * 64,
                    "expected_current_fan_mode": "low",
                    "expected_fan_modes": ["low", "high"],
                    "expected_supported_features": 9,
                },
            )
        ],
    )
    with pytest.raises(ValidationError, match="dedicated-only capability"):
        validate_workflow_graph(wf, registry)


def test_direct_submit_without_trusted_snapshot_fails_closed(db_session: Session) -> None:
    """Direct ToolExecutionEngine.submit() with only permitted caller fields fails closed without snapshot."""
    engine = ToolExecutionEngine(db_session, registry)
    with pytest.raises(
        ValidationError, match="Authoritative server-side climate fan-mode observation snapshot is required"
    ):
        engine.submit(
            capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
            input_data={
                "target_entity_id": TEST_CLIMATE_A,
                "target_fan_mode": "high",
            },
            caller_permissions={"homeassistant:actuate"},
        )


def test_generic_tools_executions_and_direct_submit_reject_forged_server_fields(
    client: TestClient, db_session: Session
) -> None:
    """Generic /api/tools/executions and direct ToolExecutionEngine.submit() reject forged server-bound fields."""
    resp = client.post(
        "/api/tools/executions",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
        json={
            "capability_id": "homeassistant.allowlisted_climate_fan_mode_actuate",
            "input_data": {
                "target_entity_id": TEST_CLIMATE_A,
                "target_fan_mode": "high",
                "expected_current_fan_mode": "low",
                "expected_fan_modes": ["low", "high"],
                "expected_supported_features": 9,
            },
        },
    )
    assert resp.status_code in (400, 422)

    engine = ToolExecutionEngine(db_session, registry)
    with pytest.raises(ValidationError, match="Caller-supplied server-bound field"):
        engine.submit(
            capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
            input_data={
                "target_entity_id": TEST_CLIMATE_A,
                "target_fan_mode": "high",
                "expected_current_fan_mode": "low",
                "expected_fan_modes": ["low", "high"],
                "expected_supported_features": 9,
            },
            caller_permissions={"homeassistant:actuate"},
        )


def test_api_fan_mode_plan_propose_and_execution_isolation(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """REST endpoints use isolated client DB override, enforce auth, and enforce capability isolation."""
    transport, state_box = make_mock_climate_fan_mode_transport(
        initial_fan_mode="low",
        fan_modes=["auto", "low", "high", "whisper_quiet"],
        supported_features=9,
    )
    orig_init = HomeAssistantClient.__init__

    def patched_init(self: HomeAssistantClient, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("http_client", httpx.AsyncClient(transport=transport))
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(HomeAssistantClient, "__init__", patched_init)

    # 1. Read-only plan
    plan_resp = client.post(
        "/api/homeassistant/climate/fan-mode/plan",
        json={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "whisper_quiet"},
    )
    assert plan_resp.status_code == 200
    assert plan_resp.json()["readiness_status"] == "ready"
    assert plan_resp.json()["is_mutation_performed"] is False
    assert len(state_box["mutation_calls"]) == 0

    # 2. Unauthenticated propose fails closed
    unauth_resp = client.post(
        "/api/homeassistant/climate/fan-mode/propose",
        json={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "whisper_quiet"},
    )
    assert unauth_resp.status_code in (401, 403)

    # 3. Authenticated propose creates awaiting_approval with bound snapshot
    propose_resp = client.post(
        "/api/homeassistant/climate/fan-mode/propose",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
        json={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "whisper_quiet"},
    )
    assert propose_resp.status_code == 201
    data = propose_resp.json()
    assert data["status"] == "awaiting_approval"
    assert data["capability_id"] == "homeassistant.allowlisted_climate_fan_mode_actuate"
    assert data["input_data"]["expected_current_fan_mode"] == "low"
    assert data["input_data"]["expected_fan_modes"] == ["auto", "low", "high", "whisper_quiet"]
    assert data["input_data"]["expected_supported_features"] == 9
    assert data["input_digest"] == compute_input_digest(data["input_data"])
    assert len(state_box["mutation_calls"]) == 0

    # 4. Status endpoint works for fan-mode execution and isolates against HVAC-mode endpoint
    exec_id = data["id"]
    status_resp = client.get(
        f"/api/homeassistant/climate/fan-mode/execution/{exec_id}",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
    )
    assert status_resp.status_code == 200
    assert status_resp.json()["id"] == exec_id

    cross_resp = client.get(
        f"/api/homeassistant/climate/mode/execution/{exec_id}",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
    )
    assert cross_resp.status_code == 404


# =====================================================================
# 4. Dispatch, Verification, Timeout & Lifecycle Tests
# =====================================================================


@pytest.mark.anyio
async def test_successful_fan_mode_dispatch_exact_payload_and_verification(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full approved execution issues exactly 1 POST to climate.set_fan_mode and verifies via GET."""
    transport, state_box = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with httpx.AsyncClient(transport=transport) as http_client:
        cap = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=http_client),
                http_client=http_client,
            )
        )
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="whisper_quiet",
            current_fan_mode="low",
            fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            supported_features=9,
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "whisper_quiet"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        done = await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})

        assert done.status == "succeeded"
        assert done.verification_status == "passed"
        assert done.output_json is not None
        assert done.output_json["dispatch_status"] == "accepted"
        assert done.output_json["verification_status"] == "verified"
        assert done.output_json["physical_device_connectivity_claimed"] is False
        assert len(state_box["mutation_calls"]) == 1
        assert state_box["mutation_calls"][0]["path"] == "/api/services/climate/set_fan_mode"
        assert state_box["mutation_calls"][0]["body"] == {
            "entity_id": TEST_CLIMATE_A,
            "fan_mode": "whisper_quiet",
        }


@pytest.mark.anyio
async def test_reordered_advertised_fan_modes_allows_dispatch_while_added_or_removed_blocks(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reordered identical fan_modes set passes, whereas added or removed modes block dispatch."""
    # Reordered passes
    t_reord, box_reord = make_mock_climate_fan_mode_transport(
        initial_fan_mode="low",
        fan_modes=["whisper_quiet", "high", "medium", "low", "auto"],
    )
    async with httpx.AsyncClient(transport=t_reord) as hc:
        cap = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc), http_client=hc
            )
        )
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="low",
            fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            supported_features=9,
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        done = await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})
        assert done.status == "succeeded"
        assert len(box_reord["mutation_calls"]) == 1

    # Added mode blocks
    t_add, box_add = make_mock_climate_fan_mode_transport(
        initial_fan_mode="low",
        fan_modes=["auto", "low", "medium", "high", "whisper_quiet", "turbo"],
    )
    async with httpx.AsyncClient(transport=t_add) as hc2:
        svc2 = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=hc2), http_client=hc2
        )
        res_add = await svc2.dispatch_fan_mode_actuation(
            TEST_CLIMATE_A,
            "high",
            expected_current_fan_mode="low",
            expected_fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            expected_supported_features=9,
        )
        assert res_add["dispatch_status"] == "blocked_precondition"
        assert len(box_add["mutation_calls"]) == 0

    # Removed mode blocks
    t_rem, box_rem = make_mock_climate_fan_mode_transport(
        initial_fan_mode="low",
        fan_modes=["auto", "low", "high"],
    )
    async with httpx.AsyncClient(transport=t_rem) as hc3:
        svc3 = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=hc3), http_client=hc3
        )
        res_rem = await svc3.dispatch_fan_mode_actuation(
            TEST_CLIMATE_A,
            "high",
            expected_current_fan_mode="low",
            expected_fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            expected_supported_features=9,
        )
        assert res_rem["dispatch_status"] == "blocked_precondition"
        assert len(box_rem["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_fan_mode_already_satisfied_skips_post_and_verifies() -> None:
    """Already-satisfied fan_mode issues zero POSTs and passes independent verification."""
    transport, state_box = make_mock_climate_fan_mode_transport(initial_fan_mode="high")
    async with httpx.AsyncClient(transport=transport) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        res = await svc.dispatch_fan_mode_actuation(TEST_CLIMATE_A, "high", execution_id="exec_sat_1")
        assert res["dispatch_status"] == "already_satisfied"
        assert res["dispatched"] is False
        assert len(state_box["mutation_calls"]) == 0
        ver = await svc.verify_fan_mode_state(TEST_CLIMATE_A, "high")
        assert ver.passed is True


@pytest.mark.anyio
@pytest.mark.parametrize("status_code", [302, 307, 401, 403, 500])
async def test_non_2xx_fan_mode_responses_rejected_never_accepted(status_code: int) -> None:
    """Redirects (302/307) and errors (401/403/500) are never treated as accepted dispatches."""
    transport, state_box = make_mock_climate_fan_mode_transport(initial_fan_mode="low", post_status=status_code)
    async with httpx.AsyncClient(transport=transport) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        expected_exc = AuthorizationError if status_code in (401, 403) else HomeAssistantConnectionError
        with pytest.raises(expected_exc):
            await svc.dispatch_fan_mode_actuation(TEST_CLIMATE_A, "high", execution_id=f"exec_{status_code}")
        assert len(state_box["mutation_calls"]) == 1


@pytest.mark.anyio
async def test_fan_mode_timeout_never_retries_and_verification_failed_persists_output(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST timeout yields timeout_uncertain (0 retries) and verification_failed persists finalized output_json."""
    transport, state_box = make_mock_climate_fan_mode_transport(
        initial_fan_mode="low", timeout_on_post=True, override_post_verify_fan_mode="low"
    )
    async with httpx.AsyncClient(transport=transport) as hc:
        cap = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc), http_client=hc
            )
        )
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="low",
            fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            supported_features=9,
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        done = await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})

        assert len(state_box["mutation_calls"]) == 1
        assert done.status == "verification_failed"
        assert done.verification_status == "failed"
        assert done.output_json is not None
        assert done.output_json["dispatch_status"] == "timeout_uncertain"
        assert done.output_json["verification_status"] == "failed"
        assert done.output_json["physical_device_connectivity_claimed"] is False


@pytest.mark.anyio
async def test_verify_fan_mode_state_enforces_single_monotonic_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Slow GET exceeding verification deadline is bounded and rejected even if response would match."""
    monkeypatch.setattr(settings, "HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS", 0.02)
    transport, state_box = make_mock_climate_fan_mode_transport(initial_fan_mode="high", get_delay_seconds=0.25)
    async with httpx.AsyncClient(transport=transport) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        res = await svc.verify_fan_mode_state(TEST_CLIMATE_A, "high", max_timeout=0.08, poll_interval=0.02)
        assert res.passed is False
        assert len(state_box["get_calls"]) == 0


@pytest.mark.anyio
async def test_fan_mode_internal_http_client_closed_on_all_paths_while_injected_kept_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Internally created AsyncClient closes on success/error/timeout/request_error/cancel; injected stays open."""
    closed_flags: list[bool] = []
    orig_async_client = httpx.AsyncClient

    for scenario in ("success", "error", "timeout", "request_error", "cancel"):
        t_ro, _ = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
        t_post, _ = make_mock_climate_fan_mode_transport(
            initial_fan_mode="low",
            post_status=500 if scenario == "error" else 200,
            timeout_on_post=(scenario == "timeout"),
            request_error_on_post=(scenario == "request_error"),
            get_delay_seconds=0.0,
        )

        class TrackedClient(orig_async_client):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                kwargs["transport"] = t_post
                super().__init__(*args, **kwargs)

            async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
                if scenario == "cancel":
                    raise asyncio.CancelledError()
                return await super().post(*args, **kwargs)

            async def aclose(self) -> None:
                closed_flags.append(True)
                await super().aclose()

        monkeypatch.setattr(httpx, "AsyncClient", TrackedClient)
        async with orig_async_client(transport=t_ro) as ro_hc:
            svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=ro_hc))
            if scenario == "success":
                res = await svc.dispatch_fan_mode_actuation(TEST_CLIMATE_A, "high", execution_id=f"c_{scenario}")
                assert res["dispatch_status"] == "accepted"
            elif scenario == "timeout":
                res = await svc.dispatch_fan_mode_actuation(TEST_CLIMATE_A, "high", execution_id=f"c_{scenario}")
                assert res["dispatch_status"] == "timeout_uncertain"
            elif scenario == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await svc.dispatch_fan_mode_actuation(TEST_CLIMATE_A, "high", execution_id=f"c_{scenario}")
            else:
                with pytest.raises(HomeAssistantConnectionError):
                    await svc.dispatch_fan_mode_actuation(TEST_CLIMATE_A, "high", execution_id=f"c_{scenario}")

    assert len(closed_flags) == 5

    # Injected client must remain open
    t_inj, _ = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with orig_async_client(transport=t_inj) as inj_hc:
        svc_inj = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=inj_hc), http_client=inj_hc
        )
        await svc_inj.dispatch_fan_mode_actuation(TEST_CLIMATE_A, "high", execution_id="inj_1")
        assert inj_hc.is_closed is False


@pytest.mark.anyio
async def test_concurrent_direct_service_fan_mode_dispatch_and_non_consumption() -> None:
    """Concurrent direct service calls allow at most one POST; blocked/already_satisfied do not consume ID."""
    t, box = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with httpx.AsyncClient(transport=t) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        orig_assess = svc._climate_service.assess_fan_mode_feasibility
        barrier = asyncio.Barrier(2)

        async def synced_assess(*args: Any, **kwargs: Any) -> ClimateFanModePlan:
            res = await orig_assess(*args, **kwargs)
            await barrier.wait()
            return res

        svc._climate_service.assess_fan_mode_feasibility = synced_assess  # type: ignore[method-assign]
        r1, r2 = await asyncio.gather(
            svc.dispatch_fan_mode_actuation(TEST_CLIMATE_A, "high", execution_id="direct_race_1"),
            svc.dispatch_fan_mode_actuation(TEST_CLIMATE_A, "high", execution_id="direct_race_1"),
            return_exceptions=True,
        )
        assert len(box["mutation_calls"]) == 1
        assert sum(1 for r in (r1, r2) if isinstance(r, AuthorizationError)) == 1


@pytest.mark.anyio
async def test_central_gate_atomic_claim_and_policy_invalidation_for_fan_mode(
    test_engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Covers central pre-claim gate, two-session claim_barrier, durable invalidation, rollback, and CAS race."""
    SessionLocalTest = sessionmaker(bind=test_engine, autocommit=False, autoflush=False)
    t_mock, box_mock = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with httpx.AsyncClient(transport=t_mock) as hc_mock:
        cap1 = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc_mock), http_client=hc_mock
            )
        )
        cap2 = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc_mock), http_client=hc_mock
            )
        )
        reg1 = CapabilityRegistry()
        reg1.register(cap1)
        reg2 = CapabilityRegistry()
        reg2.register(cap2)

        # 1. Central pre-claim gate rejection when APPROVAL_SECRET_TOKEN is unset
        with SessionLocalTest() as s_gate:
            eng = ToolExecutionEngine(s_gate, reg1)
            with trusted_climate_fan_mode_snapshot(
                entity_id=TEST_CLIMATE_A,
                target_fan_mode="high",
                current_fan_mode="low",
                fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
                supported_features=9,
            ):
                ex_gate = eng.submit(
                    capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                    input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                    caller_permissions={"homeassistant:actuate"},
                )
            eng.approve(ex_gate.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
            monkeypatch.setattr(settings, "APPROVAL_SECRET_TOKEN", "")
            with pytest.raises(AuthorizationError):
                await eng.execute(ex_gate.id, caller_permissions={"homeassistant:actuate"})
            rec_gate = ToolExecutionRepository(s_gate).get_by_id(ex_gate.id)
            assert rec_gate is not None
            assert rec_gate.status == "queued"
            assert not (rec_gate.metadata_json or {}).get("dispatch_consumed")
            monkeypatch.setattr(settings, "APPROVAL_SECRET_TOKEN", MOCK_APPROVAL_SECRET)

        # 2. Concurrent atomic DB claim across two separate sessions
        with SessionLocalTest() as s1, SessionLocalTest() as s2:
            e1 = ToolExecutionEngine(s1, reg1)
            e2 = ToolExecutionEngine(s2, reg2)
            with trusted_climate_fan_mode_snapshot(
                entity_id=TEST_CLIMATE_A,
                target_fan_mode="high",
                current_fan_mode="low",
                fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
                supported_features=9,
            ):
                ex_conc = e1.submit(
                    capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                    input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                    caller_permissions={"homeassistant:actuate"},
                )
            e1.approve(ex_conc.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
            barrier = asyncio.Barrier(2)
            r1, r2 = await asyncio.gather(
                e1.execute(ex_conc.id, caller_permissions={"homeassistant:actuate"}, claim_barrier=barrier),
                e2.execute(ex_conc.id, caller_permissions={"homeassistant:actuate"}, claim_barrier=barrier),
                return_exceptions=True,
            )
            assert sum(1 for r in (r1, r2) if isinstance(r, ToolExecution) and r.status == "succeeded") == 1
            assert sum(1 for r in (r1, r2) if isinstance(r, AuthorizationError)) == 1
            assert len(box_mock["mutation_calls"]) == 1

        # 3. Durable policy invalidation cannot be resurrected by restoring allowlist
        with SessionLocalTest() as s_inv:
            e_inv = ToolExecutionEngine(s_inv, reg1)
            with trusted_climate_fan_mode_snapshot(
                entity_id=TEST_CLIMATE_A,
                target_fan_mode="high",
                current_fan_mode="low",
                fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
                supported_features=9,
            ):
                ex_inv = e_inv.submit(
                    capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                    input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                    caller_permissions={"homeassistant:actuate"},
                )
            e_inv.approve(ex_inv.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
            monkeypatch.setattr(
                settings, "HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST", json.dumps({TEST_CLIMATE_A: ["low", "auto"]})
            )
            with pytest.raises(AuthorizationError):
                await e_inv.execute(ex_inv.id, caller_permissions={"homeassistant:actuate"})
            monkeypatch.setattr(
                settings, "HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST", json.dumps(DEFAULT_FAN_MODE_ALLOWLIST)
            )
            with pytest.raises(ValidationError, match="status 'failed'"):
                await e_inv.execute(ex_inv.id, caller_permissions={"homeassistant:actuate"})

        # 4. Claim vs invalidation race across separate file-backed SQLite NullPool connections
        race_db_path = tmp_path / "fan_mode_cas_race.db"
        race_engine = create_engine(
            f"sqlite:///{race_db_path}",
            connect_args={"check_same_thread": False, "timeout": 30.0},
            poolclass=NullPool,
        )
        Base.metadata.create_all(bind=race_engine)
        RaceSession = sessionmaker(bind=race_engine, autocommit=False, autoflush=False, expire_on_commit=False)
        try:
            with RaceSession() as s_race:
                e_race = ToolExecutionEngine(s_race, reg1)
                with trusted_climate_fan_mode_snapshot(
                    entity_id=TEST_CLIMATE_A,
                    target_fan_mode="high",
                    current_fan_mode="low",
                    fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
                    supported_features=9,
                ):
                    ex_race = e_race.submit(
                        capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                        input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                        caller_permissions={"homeassistant:actuate"},
                    )
                app_race = e_race.approve(
                    ex_race.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET
                )
                app_race_id = app_race.id
                app_race_digest = app_race.input_digest
                app_race_input = dict(app_race.input_json)
                app_race_approval_digest = app_race.approval_input_digest

            race_barrier = threading.Barrier(2)

            def _claim() -> ToolExecution | None:
                with RaceSession() as sc:
                    race_barrier.wait(timeout=5.0)
                    return ToolExecutionRepository(sc).claim_for_execution(
                        execution_id=app_race_id,
                        expected_digest=app_race_digest,
                        expected_input=app_race_input,
                        expected_approval_digest=app_race_approval_digest,
                        is_consequential=True,
                        metadata_json={"dispatch_consumed": True},
                    )

            def _inv() -> ToolExecution | None:
                with RaceSession() as si:
                    race_barrier.wait(timeout=5.0)
                    return ToolExecutionRepository(si).invalidate_queued_approval_atomically(
                        execution_id=app_race_id,
                        expected_digest=app_race_digest,
                        expected_approval_digest=app_race_approval_digest,
                        reason="Concurrent fan-mode policy invalidation",
                        capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                        ledger_payload={"reason": "Concurrent fan-mode policy invalidation"},
                    )

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fc = pool.submit(_claim)
                fi = pool.submit(_inv)
                c_res = fc.result(timeout=10.0)
                i_res = fi.result(timeout=10.0)
            assert (c_res is not None) ^ (i_res is not None)
        finally:
            race_engine.dispose()


# =====================================================================
# 5. Security & Reliability Remediation Regression Tests
# =====================================================================


@pytest.mark.anyio
async def test_two_separately_approved_executions_serialized_by_entity_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two separately approved executions for the same entity racing end-to-end result in at most one mutation."""
    monkeypatch.setattr(
        settings,
        "HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST",
        json.dumps({TEST_CLIMATE_A: ["auto", "low", "high", "whisper_quiet"]}),
    )
    race_db_path = tmp_path / "two_exec_entity_lock.db"
    race_engine = create_engine(
        f"sqlite:///{race_db_path}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=race_engine)
    RaceSession = sessionmaker(bind=race_engine, autocommit=False, autoflush=False, expire_on_commit=False)

    shared_state: dict[str, Any] = {
        "current_fan_mode": "low",
        "fan_modes": ["auto", "low", "high", "whisper_quiet"],
        "supported_features": 9,
        "mutation_calls": [],
    }
    state_lock = threading.Lock()

    def _make_shared_transport() -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            with state_lock:
                if request.method == "GET" and request.url.path == f"/api/states/{TEST_CLIMATE_A}":
                    return httpx.Response(
                        200,
                        json={
                            "entity_id": TEST_CLIMATE_A,
                            "state": "cool",
                            "attributes": {
                                "fan_mode": shared_state["current_fan_mode"],
                                "fan_modes": list(shared_state["fan_modes"]),
                                "supported_features": shared_state["supported_features"],
                            },
                        },
                    )
                if request.method == "POST" and request.url.path == "/api/services/climate/set_fan_mode":
                    body = json.loads(request.content.decode("utf-8"))
                    shared_state["mutation_calls"].append(body)
                    shared_state["current_fan_mode"] = body["fan_mode"]
                    return httpx.Response(200, json=[{"entity_id": TEST_CLIMATE_A}])
                return httpx.Response(404, json={"detail": "Not found"})

        return httpx.MockTransport(handler)

    try:
        t1 = _make_shared_transport()
        t2 = _make_shared_transport()
        async with httpx.AsyncClient(transport=t1) as hc1, httpx.AsyncClient(transport=t2) as hc2:
            cap1 = HomeAssistantClimateFanModeActuationCapability(
                service=HomeAssistantClimateActuationService(
                    readonly_client=HomeAssistantClient(http_client=hc1), http_client=hc1
                )
            )
            cap2 = HomeAssistantClimateFanModeActuationCapability(
                service=HomeAssistantClimateActuationService(
                    readonly_client=HomeAssistantClient(http_client=hc2), http_client=hc2
                )
            )
            reg1 = CapabilityRegistry()
            reg1.register(cap1)
            reg2 = CapabilityRegistry()
            reg2.register(cap2)

            with RaceSession() as setup_db:
                eng_setup = ToolExecutionEngine(setup_db, reg1)
                with trusted_climate_fan_mode_snapshot(
                    entity_id=TEST_CLIMATE_A,
                    target_fan_mode="auto",
                    current_fan_mode="low",
                    fan_modes=["auto", "low", "high", "whisper_quiet"],
                    supported_features=9,
                ):
                    ex1 = eng_setup.submit(
                        capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                        input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "auto"},
                        caller_permissions={"homeassistant:actuate"},
                    )
                eng_setup.approve(ex1.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

                with trusted_climate_fan_mode_snapshot(
                    entity_id=TEST_CLIMATE_A,
                    target_fan_mode="high",
                    current_fan_mode="low",
                    fan_modes=["auto", "low", "high", "whisper_quiet"],
                    supported_features=9,
                ):
                    ex2 = eng_setup.submit(
                        capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                        input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                        caller_permissions={"homeassistant:actuate"},
                    )
                eng_setup.approve(ex2.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
                ex1_id, ex2_id = ex1.id, ex2.id

            async def _run_exec(exec_id: str, reg: CapabilityRegistry) -> str:
                with RaceSession() as s:
                    eng = ToolExecutionEngine(s, reg)
                    res = await eng.execute(exec_id, caller_permissions={"homeassistant:actuate"})
                    return res.status

            statuses = await asyncio.gather(_run_exec(ex1_id, reg1), _run_exec(ex2_id, reg2))
            assert statuses.count("succeeded") == 1
            assert statuses.count("failed") == 1
            assert len(shared_state["mutation_calls"]) == 1
            assert shared_state["current_fan_mode"] in ("auto", "high")

            # Lock must be released (row deleted) cleanly after completion
            with RaceSession() as check_db:
                lock_row = HomeAssistantDispatchLockRepository(check_db).get_lock(TEST_CLIMATE_A)
                assert lock_row is None
    finally:
        race_engine.dispose()


def test_cross_process_entity_dispatch_lock_and_uncertain_hold(tmp_path: Path) -> None:
    """Real OS subprocesses compete for SQLite entity lock; crash TTL recovers; uncertain_hold stays fail-closed."""
    db_path = tmp_path / "cross_process_lock.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    engine.dispose()

    worker_script = (
        "import pathlib, sys, time\n"
        "from sqlalchemy import create_engine\n"
        "from sqlalchemy.orm import sessionmaker\n"
        "from sqlalchemy.pool import NullPool\n"
        "from pico.repositories.ha_dispatch_lock_repo import HomeAssistantDispatchLockRepository\n"
        "db_url, eid, exid, ready_file, wait_ready = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]\n"
        "if wait_ready == '1':\n"
        "    deadline = time.monotonic() + 10.0\n"
        "    while not pathlib.Path(ready_file).exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.02)\n"
        "eng = create_engine(db_url, connect_args={'check_same_thread': False, 'timeout': 30.0}, poolclass=NullPool)\n"
        "S = sessionmaker(bind=eng, autocommit=False, autoflush=False)\n"
        "with S() as s:\n"
        "    repo = HomeAssistantDispatchLockRepository(s)\n"
        "    tok = repo.acquire_lock(entity_id=eid, execution_id=exid, lease_seconds=30.0)\n"
        "    print('ACQUIRED' if tok else 'BLOCKED', flush=True)\n"
        "    if tok and wait_ready == '0':\n"
        "        pathlib.Path(ready_file).write_text(tok, encoding='utf-8')\n"
        "        time.sleep(0.5)\n"
        "eng.dispose()\n"
    )
    db_url = f"sqlite:///{db_path}"
    ready_file = tmp_path / "lock_ready.txt"
    p1 = subprocess.Popen(
        [sys.executable, "-c", worker_script, db_url, TEST_CLIMATE_A, "proc-1", str(ready_file), "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker_script, db_url, TEST_CLIMATE_A, "proc-2", str(ready_file), "1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
    finally:
        for proc in (p1, p2):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    outcomes = [out1.strip(), out2.strip()]
    assert outcomes.count("ACQUIRED") == 1
    assert outcomes.count("BLOCKED") == 1

    # Verify crash TTL recovery vs uncertain_hold fail-closed behavior
    engine2 = create_engine(
        db_url,
        connect_args={"check_same_thread": False, "timeout": 30.0},
        poolclass=NullPool,
    )
    S2 = sessionmaker(bind=engine2, autocommit=False, autoflush=False)
    try:
        with S2() as s:
            repo = HomeAssistantDispatchLockRepository(s)
            # Force expired held lease (simulating crashed worker)
            from datetime import datetime, timedelta, timezone

            row = repo.get_lock(TEST_CLIMATE_A)
            assert row is not None
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
            s.commit()

            # Expired held lock can be reclaimed
            tok = repo.acquire_lock(entity_id=TEST_CLIMATE_A, execution_id="recover-1", lease_seconds=10.0)
            assert tok is not None

            # Mark uncertain_hold and expire lease — must STILL block acquire_lock
            assert repo.mark_uncertain_hold(entity_id=TEST_CLIMATE_A, owner_token=tok, reason="timeout") is True
            row = repo.get_lock(TEST_CLIMATE_A)
            assert row is not None
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
            s.commit()

            assert (
                repo.acquire_lock(entity_id=TEST_CLIMATE_A, execution_id="after-uncertain", lease_seconds=10.0) is None
            )
            assert repo.release_lock(entity_id=TEST_CLIMATE_A, owner_token=tok, allow_uncertain_release=False) is False
            assert repo.reconcile_uncertain_hold(entity_id=TEST_CLIMATE_A) is True
            assert (
                repo.acquire_lock(entity_id=TEST_CLIMATE_A, execution_id="after-reconcile", lease_seconds=10.0)
                is not None
            )
    finally:
        engine2.dispose()


@pytest.mark.anyio
async def test_canonical_base_url_rejects_path_prefix_and_preserves_host_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-only base URL targets identical GET/POST origin; path-prefixed URL fails closed before POST."""
    observed_urls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed_urls.append((request.method, str(request.url)))
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "entity_id": TEST_CLIMATE_A,
                    "state": "cool",
                    "attributes": {"fan_mode": "low", "fan_modes": ["low", "high"], "supported_features": 9},
                },
            )
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        svc = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(base_url="http://127.0.0.1:8123/", http_client=hc),
            http_client=hc,
        )
        res = await svc.dispatch_fan_mode_actuation(
            target_entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            execution_id="url-ok",
            expected_current_fan_mode="low",
            expected_fan_modes=["low", "high"],
            expected_supported_features=9,
        )
        assert res["dispatch_status"] == "accepted"
        assert observed_urls[0] == ("GET", f"http://127.0.0.1:8123/api/states/{TEST_CLIMATE_A}")
        assert observed_urls[1] == ("POST", "http://127.0.0.1:8123/api/services/climate/set_fan_mode")

    monkeypatch.setattr(settings, "HOME_ASSISTANT_BASE_URL", "http://127.0.0.1:8123/hass")
    with pytest.raises(ValidationError, match="path prefix"):
        validate_climate_fan_mode_actuation_preconditions(TEST_CLIMATE_A, "high")
    with pytest.raises(ValidationError, match="path prefix"):
        HomeAssistantClient._validate_and_sanitize_url("http://127.0.0.1:8123/hass")


@pytest.mark.parametrize("bad_timeout", [float("inf"), float("-inf"), float("nan"), 0.0, -1.0, True])
@pytest.mark.anyio
async def test_verification_timeout_rejects_non_finite_and_non_positive(
    bad_timeout: Any, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-finite, boolean, zero, or negative verification timeouts fail closed and reach terminal status."""
    from pico.core.config import Settings

    monkeypatch.setenv("HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS", str(bad_timeout))
    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None)
    monkeypatch.delenv("HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS", raising=False)

    transport, _ = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with httpx.AsyncClient(transport=transport) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        with pytest.raises(ValidationError, match="max_timeout"):
            await svc.verify_fan_mode_state(TEST_CLIMATE_A, "high", max_timeout=bad_timeout)

        # Even if settings is mutated directly bypassing Pydantic, execution reaches terminal verification_failed
        cap = HomeAssistantClimateFanModeActuationCapability(service=svc)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="low",
            fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            supported_features=9,
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        monkeypatch.setattr(settings, "HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS", bad_timeout)
        final_ex = await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})
        assert final_ex.status == "verification_failed"
        assert final_ex.output_json["success"] is False
        assert final_ex.output_json["verification_status"] == "failed"


@pytest.mark.anyio
async def test_legitimate_spaced_fan_modes_supported_and_case_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Legitimate internal-space modes like 'medium low'/'medium high' work; case/whitespace/controls fail."""
    monkeypatch.setattr(
        settings,
        "HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST",
        json.dumps({TEST_CLIMATE_A: ["medium low", "medium high", "auto"]}),
    )
    transport, _ = make_mock_climate_fan_mode_transport(
        initial_fan_mode="medium low",
        fan_modes=["auto", "medium low", "medium high"],
    )
    async with httpx.AsyncClient(transport=transport) as hc:
        climate_svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=hc))
        plan = await climate_svc.assess_fan_mode_feasibility(TEST_CLIMATE_A, "medium high")
        assert plan.readiness_status == "ready"
        assert plan.requested_fan_mode == "medium high"

        case_plan = await climate_svc.assess_fan_mode_feasibility(TEST_CLIMATE_A, "Medium High")
        assert case_plan.is_feasible is False
        assert case_plan.readiness_status == "fan_mode_not_permitted"
        with pytest.raises(ValidationError, match="not permitted"):
            validate_climate_fan_mode_actuation_preconditions(TEST_CLIMATE_A, "Medium High")

    from pico.homeassistant.climate import validate_fan_mode_value

    for bad in (" medium low", "medium low ", "medium\tlow", "medium\nlow", "medium*"):
        with pytest.raises(ValidationError):
            validate_fan_mode_value(bad)


@pytest.mark.parametrize("sentinel", ["unknown", "unavailable", "unreachable", "UNKNOWN", "Unavailable"])
@pytest.mark.anyio
async def test_reserved_state_sentinels_rejected_as_target_fan_modes(
    sentinel: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reserved HA state sentinels are rejected as target fan modes even if allowlisted and advertised."""
    monkeypatch.setattr(
        settings,
        "HOME_ASSISTANT_CLIMATE_FAN_MODE_ALLOWLIST",
        json.dumps({TEST_CLIMATE_A: ["low", sentinel]}),
    )
    with pytest.raises(ValidationError, match="reserved state sentinel"):
        validate_climate_fan_mode_allowlist()
    with pytest.raises(ValidationError, match="reserved state sentinel"):
        validate_climate_fan_mode_actuation_preconditions(TEST_CLIMATE_A, sentinel)


@pytest.mark.anyio
async def test_output_bounds_enforced_before_post_and_across_outcomes(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversized target modes fail before POST; large fan_modes lists stay bounded within max_output_bytes."""
    long_ascii = "a" * 65
    long_non_ascii = "ü" * 65
    for bad_mode in (long_ascii, long_non_ascii):
        with pytest.raises(ValidationError):
            validate_climate_fan_mode_actuation_preconditions(TEST_CLIMATE_A, bad_mode)

    # Large advertised fan_modes list stays bounded in outputs
    many_modes = [f"mode_{i}" for i in range(60)]
    many_modes[0] = "low"
    many_modes[1] = "high"
    transport, state_box = make_mock_climate_fan_mode_transport(initial_fan_mode="low", fan_modes=many_modes)
    async with httpx.AsyncClient(transport=transport) as hc:
        cap = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc), http_client=hc
            )
        )
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="low",
            fan_modes=many_modes,
            supported_features=9,
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        final_ex = await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})
        assert final_ex.status == "succeeded"
        assert len(json.dumps(final_ex.output_json).encode("utf-8")) <= cap.metadata.max_output_bytes

    # If max_output_bytes is too small to hold worst-case envelope, abort before POST
    transport2, box2 = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with httpx.AsyncClient(transport=transport2) as hc2:
        cap_small = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc2), http_client=hc2
            )
        )
        from dataclasses import replace

        monkeypatch.setattr(cap_small, "metadata", replace(cap_small.metadata, max_output_bytes=128))
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap_small},
        )
        engine2 = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="low",
            fan_modes=["auto", "low", "high", "whisper_quiet"],
            supported_features=9,
        ):
            ex_small = engine2.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine2.approve(ex_small.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        failed_small = await engine2.execute(ex_small.id, caller_permissions={"homeassistant:actuate"})
        assert failed_small.status == "failed"
        assert len(box2["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_redirect_rejected_even_with_follow_redirects_client() -> None:
    """Injected httpx client with follow_redirects=True still sends exactly one POST and rejects 307."""
    post_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "entity_id": TEST_CLIMATE_A,
                    "state": "cool",
                    "attributes": {"fan_mode": "low", "fan_modes": ["low", "high"], "supported_features": 9},
                },
            )
        if request.method == "POST":
            post_count += 1
            return httpx.Response(307, headers={"Location": "http://127.0.0.1:8123/redirected"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        with pytest.raises(HomeAssistantConnectionError, match="unexpected HTTP status.*307"):
            await svc.dispatch_fan_mode_actuation(
                target_entity_id=TEST_CLIMATE_A,
                target_fan_mode="high",
                execution_id="redir-1",
                expected_current_fan_mode="low",
                expected_fan_modes=["low", "high"],
                expected_supported_features=9,
            )
        assert post_count == 1
        assert hc.is_closed is False


@pytest.mark.anyio
async def test_verifier_exception_finalizes_nested_output_data(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When verify_fan_mode_state raises after accepted POST, nested output_json is finalized as failed."""
    transport, _ = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with httpx.AsyncClient(transport=transport) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)

        async def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("verifier crash")

        monkeypatch.setattr(svc, "verify_fan_mode_state", _boom)
        cap = HomeAssistantClimateFanModeActuationCapability(service=svc)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="low",
            fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            supported_features=9,
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        final_ex = await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})
        assert final_ex.status == "verification_failed"
        assert final_ex.output_json["success"] is False
        assert final_ex.output_json["verification_status"] == "failed"
        assert final_ex.output_json["dispatch_status"] == "accepted"
        assert final_ex.output_json["physical_device_connectivity_claimed"] is False


def test_sanitizer_preserves_supported_features_with_many_preceding_attributes() -> None:
    """Sanitizer preserves supported_features within 12-key/1024-byte bounds even after 12+ other keys."""
    attrs = {
        "friendly_name": "Living Room",
        "current_temperature": 22.5,
        "temperature": 23.0,
        "target_temp_high": 25.0,
        "target_temp_low": 20.0,
        "hvac_action": "cooling",
        "preset_mode": "none",
        "preset_modes": ["none", "eco"],
        "swing_mode": "off",
        "swing_modes": ["off", "vertical"],
        "current_humidity": 45,
        "humidity": 50,
        "fan_mode": "low",
        "fan_modes": ["low", "high"],
        "supported_features": 9,
    }
    sanitized = sanitize_entity_attributes(attrs)
    assert len(sanitized) <= 12
    assert len(json.dumps(sanitized).encode("utf-8")) <= 1024
    assert sanitized["supported_features"] == 9
    assert sanitized["fan_mode"] == "low"
    assert sanitized["fan_modes"] == ["low", "high"]


@pytest.mark.parametrize("bad_token", [None, "", "   ", "tökén-non-ascii", 12345])
def test_approval_token_comparison_rejects_non_ascii_whitespace_and_coercion(
    db_session: Session, bad_token: Any
) -> None:
    """Approval token comparison fails closed with AuthorizationError on empty, whitespace, non-ASCII, or non-str."""
    engine = ToolExecutionEngine(db_session, registry)
    with trusted_climate_fan_mode_snapshot(
        entity_id=TEST_CLIMATE_A,
        target_fan_mode="high",
        current_fan_mode="low",
        fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
        supported_features=9,
    ):
        ex = engine.submit(
            capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
            input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
            caller_permissions={"homeassistant:actuate"},
        )
    with pytest.raises(AuthorizationError):
        engine.approve(ex.id, approver="operator@pico.local", approval_token=bad_token)


@pytest.mark.anyio
async def test_stale_allowlist_digest_rejected_while_lock_held(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing the allowlist digest after approval is rejected while holding the lock, with zero POSTs."""
    transport, state_box = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with httpx.AsyncClient(transport=transport) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        res = await svc.dispatch_fan_mode_actuation(
            target_entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            execution_id="digest-stale-1",
            expected_current_fan_mode="low",
            expected_fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            expected_supported_features=9,
            expected_fan_mode_allowlist_digest="0" * 64,
            db=db_session,
        )
        assert res["dispatched"] is False
        assert res["dispatch_status"] == "blocked_precondition"
        assert "allowlist digest" in res["reason"].lower()
        assert len(state_box["mutation_calls"]) == 0
        assert HomeAssistantDispatchLockRepository(db_session).get_lock(TEST_CLIMATE_A) is None


@pytest.mark.anyio
async def test_oversized_metadata_rejected_and_already_satisfied_timeout_within_budget(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversized current_fan_mode or >64 fan_modes fail before POST; already_satisfied/timeout_uncertain fit budget."""
    # 1. Oversized current_fan_mode and >64 fan_modes rejected in feasibility/dispatch before POST
    too_many_modes = [f"m_{i}" for i in range(65)]
    too_many_modes[0] = "low"
    too_many_modes[1] = "high"
    t_many, box_many = make_mock_climate_fan_mode_transport(initial_fan_mode="low", fan_modes=too_many_modes)
    async with httpx.AsyncClient(transport=t_many) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        res_many = await svc.dispatch_fan_mode_actuation(
            target_entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            execution_id="many-modes-1",
        )
        assert res_many["dispatched"] is False
        assert res_many["dispatch_status"] == "blocked_precondition"
        assert len(box_many["mutation_calls"]) == 0

    t_long_cur, box_long_cur = make_mock_climate_fan_mode_transport(
        initial_fan_mode="x" * 65,
        fan_modes=["low", "high", "x" * 65],
    )
    async with httpx.AsyncClient(transport=t_long_cur) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        res_cur = await svc.dispatch_fan_mode_actuation(
            target_entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            execution_id="long-cur-1",
        )
        assert res_cur["dispatched"] is False
        assert res_cur["dispatch_status"] == "blocked_precondition"
        assert len(box_long_cur["mutation_calls"]) == 0

    # 2. already_satisfied output stays within max_output_bytes
    t_sat, box_sat = make_mock_climate_fan_mode_transport(initial_fan_mode="high")
    async with httpx.AsyncClient(transport=t_sat) as hc:
        cap_sat = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc), http_client=hc
            )
        )
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap_sat},
        )
        eng_sat = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="high",
            fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            supported_features=9,
        ):
            ex_sat = eng_sat.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        eng_sat.approve(ex_sat.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        res_sat = await eng_sat.execute(ex_sat.id, caller_permissions={"homeassistant:actuate"})
        assert res_sat.status == "succeeded"
        assert len(box_sat["mutation_calls"]) == 0
        assert len(json.dumps(res_sat.output_json).encode("utf-8")) <= cap_sat.metadata.max_output_bytes

    # 3. timeout_uncertain output stays within max_output_bytes
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "entity_id": TEST_CLIMATE_A,
                    "state": "cool",
                    "attributes": {
                        "fan_mode": "low",
                        "fan_modes": ["auto", "low", "medium", "high", "whisper_quiet"],
                        "supported_features": 9,
                    },
                },
            )
        raise httpx.ReadTimeout("simulated timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler)) as hc:
        cap_to = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc), http_client=hc
            )
        )
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap_to},
        )
        monkeypatch.setattr(settings, "HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(settings, "HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS", 0.01)
        eng_to = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="low",
            fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            supported_features=9,
        ):
            ex_to = eng_to.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        eng_to.approve(ex_to.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        res_to = await eng_to.execute(ex_to.id, caller_permissions={"homeassistant:actuate"})
        assert res_to.status == "verification_failed"
        assert res_to.output_json["dispatch_status"] == "timeout_uncertain"
        assert len(json.dumps(res_to.output_json).encode("utf-8")) <= cap_to.metadata.max_output_bytes
        HomeAssistantDispatchLockRepository(db_session).reconcile_uncertain_hold(entity_id=TEST_CLIMATE_A)


def test_reconcile_hold_endpoint_requires_auth_and_clears_uncertain_hold(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /api/homeassistant/climate/fan-mode/reconcile-hold clears uncertain_hold only after checks."""
    repo = HomeAssistantDispatchLockRepository(db_session)
    tok = repo.acquire_lock(entity_id=TEST_CLIMATE_A, execution_id="exec-held-1", lease_seconds=30.0)
    assert tok is not None
    assert repo.mark_uncertain_hold(entity_id=TEST_CLIMATE_A, owner_token=tok, reason="timeout") is True

    # Missing approval token fails closed
    r_unauth = client.post(
        "/api/homeassistant/climate/fan-mode/reconcile-hold",
        json={"entity_id": TEST_CLIMATE_A, "confirm_no_pending_request": True},
    )
    assert r_unauth.status_code == 403

    # confirm_no_pending_request=False fails closed
    r_unconf = client.post(
        "/api/homeassistant/climate/fan-mode/reconcile-hold",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
        json={"entity_id": TEST_CLIMATE_A, "confirm_no_pending_request": False},
    )
    assert r_unconf.status_code in (400, 422)

    # Valid reconciliation with readable HA state clears the hold
    from pico.homeassistant.contracts import ClimateFanModePlan

    async def _mock_assess(self: Any, target_entity_id: str, target_fan_mode: str) -> ClimateFanModePlan:
        return ClimateFanModePlan(
            plan_id="plan_mock_1",
            input_digest="0" * 64,
            entity_id=target_entity_id,
            requested_fan_mode=target_fan_mode,
            current_fan_mode="low",
            fan_modes=["auto", "low", "high"],
            supported_features=9,
            is_feasible=True,
            readiness_status="ready",
            fan_mode_authorized=True,
            is_mutation_performed=False,
            physical_device_connectivity_claimed=False,
        )

    monkeypatch.setattr(HomeAssistantClimateService, "assess_fan_mode_feasibility", _mock_assess)
    r_ok = client.post(
        "/api/homeassistant/climate/fan-mode/reconcile-hold",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
        json={
            "entity_id": TEST_CLIMATE_A,
            "confirm_no_pending_request": True,
            "expected_owner_execution_id": "exec-held-1",
        },
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["reconciled"] is True
    assert body["cleared_status"] == "uncertain_hold"
    assert body["observed_fan_mode"] == "low"
    assert repo.get_lock(TEST_CLIMATE_A) is None


@pytest.mark.anyio
async def test_lock_cleanup_failure_during_verify_reaches_terminal_status(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If lock release raises during verify(), execution still reaches a terminal status (not stuck verifying)."""
    transport, _ = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with httpx.AsyncClient(transport=transport) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        cap = HomeAssistantClimateFanModeActuationCapability(service=svc)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="low",
            fan_modes=["auto", "low", "medium", "high", "whisper_quiet"],
            supported_features=9,
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        def _boom_release(*args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("sqlite database is locked")

        monkeypatch.setattr(HomeAssistantDispatchLockRepository, "release_lock", _boom_release)
        final_ex = await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})
        assert final_ex.status == "succeeded"
        assert final_ex.output_json["verification_details"]["lock_cleanup_error"] == "sqlite database is locked"


def test_ipv6_brackets_preserved_in_sanitized_base_url() -> None:
    """IPv6 literals retain brackets in the canonical validated Home Assistant URL."""
    url = HomeAssistantClient._validate_and_sanitize_url("https://[::1]:8123/")
    assert url == "https://[::1]:8123"
    svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(base_url="https://[::1]:8123/"))
    assert svc._base_url == "https://[::1]:8123"


@pytest.mark.anyio
async def test_preflight_cancellation_releases_entity_lock(db_session: Session) -> None:
    """Cancelling preflight GET before POST releases the entity lock cleanly."""

    async def _slow_get(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(5.0)

    transport, box = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
    async with httpx.AsyncClient(transport=transport) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        svc._climate_service.assess_fan_mode_feasibility = _slow_get  # type: ignore[method-assign]
        task = asyncio.create_task(
            svc.dispatch_fan_mode_actuation(
                target_entity_id=TEST_CLIMATE_A,
                target_fan_mode="high",
                execution_id="cancel-preflight-1",
                db=db_session,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(box["mutation_calls"]) == 0
        assert HomeAssistantDispatchLockRepository(db_session).get_lock(TEST_CLIMATE_A) is None


@pytest.mark.anyio
async def test_blocked_output_and_tiny_fallback_respect_max_output_bytes(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocked dispatch with 16 x 64-char 2-byte UTF-8 modes and 128-byte engine fallback respect max_output_bytes."""
    from dataclasses import replace

    non_ascii_modes = [f"{chr(0x00FC) * 58}_{i:02d}" for i in range(16)]
    non_ascii_modes[0] = "low"
    non_ascii_modes[1] = "high"
    t, _ = make_mock_climate_fan_mode_transport(initial_fan_mode="low", fan_modes=non_ascii_modes)
    async with httpx.AsyncClient(transport=t) as hc:
        cap = HomeAssistantClimateFanModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc), http_client=hc
            )
        )
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_fan_mode_actuate": cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_fan_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_fan_mode="high",
            current_fan_mode="low",
            fan_modes=["low", "high"],
            supported_features=9,
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_fan_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_fan_mode": "high"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        blocked_ex = await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})
        assert blocked_ex.status == "failed"
        assert len(json.dumps(blocked_ex.output_json).encode("utf-8")) <= cap.metadata.max_output_bytes

    # Tiny 128-byte limit on post-verification fallback
    fallback = ToolExecutionEngine._build_bounded_fallback_output(
        {"entity_id": TEST_CLIMATE_A, "dispatch_status": "accepted"},
        128,
        error_text="Finalized output size exceeded limit",
    )
    assert fallback is not None
    assert len(json.dumps(fallback).encode("utf-8")) <= 128
    assert replace(cap.metadata, max_output_bytes=128).max_output_bytes == 128


@pytest.mark.anyio
async def test_verify_entity_mismatch_and_lone_surrogate_fan_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Entity mismatch keeps diagnostic out of reported_fan_mode; lone surrogate returns ValidationError."""
    from pico.homeassistant.climate import validate_fan_mode_value

    with pytest.raises(ValidationError, match="non-UTF-8"):
        validate_fan_mode_value("bad\ud800mode")

    def _mismatch_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "entity_id": "climate." + ("x" * 5000),
                "state": "cool",
                "attributes": {"fan_mode": "low", "fan_modes": ["low", "high"], "supported_features": 9},
            },
        )

    # Use a deterministic fake clock so Windows CI scheduler jitter cannot overwrite
    # 'entity_mismatch' with 'deadline_exceeded' during the 50 ms polling window.
    loop = asyncio.get_running_loop()
    now = 0.0

    def _fake_time() -> float:
        return now

    async def _fake_sleep(delay: float) -> None:
        nonlocal now
        now += delay

    monkeypatch.setattr(loop, "time", _fake_time)
    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mismatch_handler)) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        ver = await svc.verify_fan_mode_state(TEST_CLIMATE_A, "high", max_timeout=0.05, poll_interval=0.01)
        assert ver.passed is False
        assert ver.details["reported_fan_mode"] is None
        assert ver.details["diagnostic_status"] == "entity_mismatch"


def test_sanitizer_preserves_unit_and_legacy_metadata_with_oversized_fan_modes() -> None:
    """Sanitizer preserves unit_of_measurement and legacy setpoint keys even with 12 keys or large fan_modes."""
    attrs_12 = {
        "friendly_name": "Living Room",
        "device_class": "climate",
        "current_temperature": 22.5,
        "temperature": 23.0,
        "target_temp_high": 25.0,
        "target_temp_low": 20.0,
        "hvac_action": "cooling",
        "preset_mode": "none",
        "swing_mode": "off",
        "current_humidity": 45,
        "supported_features": 9,
        "unit_of_measurement": "C",
        "fan_mode": "low",
        "fan_modes": ["low", "high"],
    }
    sanitized_12 = sanitize_entity_attributes(attrs_12)
    assert sanitized_12["unit_of_measurement"] == "C"
    assert sanitized_12["supported_features"] == 9

    attrs_huge_fan = {
        "supported_features": 9,
        "temperature_unit": "C",
        "min_temp": 16.0,
        "max_temp": 30.0,
        "fan_modes": [chr(0x00FC) * 64 for _ in range(4)],
        "fan_mode": "low",
    }
    sanitized_huge = sanitize_entity_attributes(attrs_huge_fan)
    assert sanitized_huge["supported_features"] == 9
    assert sanitized_huge["temperature_unit"] == "C"
    assert sanitized_huge["min_temp"] == 16.0
    assert sanitized_huge["max_temp"] == 30.0
    assert len(json.dumps(sanitized_huge).encode("utf-8")) <= 1024


@pytest.mark.anyio
async def test_competing_sqlite_writer_bounded_lock_wait_and_failed_uncertain_hold_reporting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Competing SQLite writer does not hang past short execution deadline; failed hold write is never masked."""
    import sqlite3
    import time

    db_path = tmp_path / "contended_lock.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=eng)
    S = sessionmaker(bind=eng, autocommit=False, autoflush=False)

    # Hold an exclusive SQLite write lock in a separate connection
    raw_conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    raw_conn.execute("BEGIN EXCLUSIVE")
    try:
        transport, box = make_mock_climate_fan_mode_transport(initial_fan_mode="low")
        async with httpx.AsyncClient(transport=transport) as hc:
            svc = HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc), http_client=hc
            )
            short_deadline = asyncio.get_running_loop().time() + 0.15
            t0 = time.monotonic()
            with S() as s:
                with pytest.raises(Exception):
                    await svc.dispatch_fan_mode_actuation(
                        target_entity_id=TEST_CLIMATE_A,
                        target_fan_mode="high",
                        execution_id="contended-short-1",
                        execution_deadline=short_deadline,
                        db=s,
                    )
            elapsed = time.monotonic() - t0
            assert elapsed < 2.0
            assert len(box["mutation_calls"]) == 0
    finally:
        raw_conn.execute("ROLLBACK")
        raw_conn.close()

    # Verify timeout_uncertain reports uncertain_hold_persisted=False if mark_uncertain_hold fails
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "entity_id": TEST_CLIMATE_A,
                    "state": "cool",
                    "attributes": {
                        "fan_mode": "low",
                        "fan_modes": ["auto", "low", "high"],
                        "supported_features": 9,
                    },
                },
            )
        raise httpx.ReadTimeout("simulated timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler)) as hc:
        svc = HomeAssistantClimateActuationService(readonly_client=HomeAssistantClient(http_client=hc), http_client=hc)
        monkeypatch.setattr(
            HomeAssistantDispatchLockRepository,
            "mark_uncertain_hold",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("db write failed")),
        )
        with S() as s:
            res = await svc.dispatch_fan_mode_actuation(
                target_entity_id=TEST_CLIMATE_A,
                target_fan_mode="high",
                execution_id="hold-fail-report-1",
                execution_deadline=asyncio.get_running_loop().time() + 1.0,
                db=s,
            )
            assert res["dispatch_status"] == "timeout_uncertain"
            assert res["uncertain_hold_persisted"] is False
            assert "RuntimeError" in res["uncertain_hold_error"]
            # Lock remains in non-reclaimable 'dispatching' state fail-closed
            lock_row = HomeAssistantDispatchLockRepository(s).get_lock(TEST_CLIMATE_A)
            assert lock_row is not None
            assert lock_row.status == "dispatching"
    eng.dispose()


@pytest.mark.anyio
async def test_mark_dispatching_uses_remaining_execution_budget_after_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mark_dispatching() receives busy_timeout_ms from remaining post-preflight budget, not initial lock_busy_ms."""
    db_path = tmp_path / "budget_after_preflight.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=eng)
    S = sessionmaker(bind=eng, autocommit=False, autoflush=False)

    loop = asyncio.get_running_loop()
    clock = [100.0]
    monkeypatch.setattr(loop, "time", lambda: clock[0])

    captured_acquire_ms: list[int | None] = []
    captured_dispatching_ms: list[int | None] = []
    orig_acquire = HomeAssistantDispatchLockRepository.acquire_lock
    orig_mark_dispatching = HomeAssistantDispatchLockRepository.mark_dispatching

    def _spy_acquire(self, *args: Any, **kwargs: Any) -> str | None:
        captured_acquire_ms.append(kwargs.get("busy_timeout_ms"))
        return orig_acquire(self, *args, **kwargs)

    def _spy_mark_dispatching(self, *args: Any, **kwargs: Any) -> bool:
        captured_dispatching_ms.append(kwargs.get("busy_timeout_ms"))
        return orig_mark_dispatching(self, *args, **kwargs)

    monkeypatch.setattr(HomeAssistantDispatchLockRepository, "acquire_lock", _spy_acquire)
    monkeypatch.setattr(HomeAssistantDispatchLockRepository, "mark_dispatching", _spy_mark_dispatching)

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            # Simulate 1.0s consumed during preflight (remaining budget drops from 1.5s to 0.5s)
            clock[0] = 101.0
            return httpx.Response(
                200,
                json={
                    "entity_id": TEST_CLIMATE_A,
                    "state": "cool",
                    "attributes": {
                        "fan_mode": "low",
                        "fan_modes": ["auto", "low", "high"],
                        "supported_features": 9,
                    },
                },
            )
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as hc:
        svc = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=hc), http_client=hc
        )
        with S() as s:
            res = await svc.dispatch_fan_mode_actuation(
                target_entity_id=TEST_CLIMATE_A,
                target_fan_mode="high",
                execution_id="budget-after-preflight-1",
                execution_deadline=101.5,
                db=s,
            )
            assert res["dispatched"] is True
            assert res["dispatch_status"] == "accepted"

    assert captured_acquire_ms == [750]
    assert captured_dispatching_ms == [250]
    eng.dispose()
