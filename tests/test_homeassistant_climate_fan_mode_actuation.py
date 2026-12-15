import asyncio
import concurrent.futures
import json
import threading
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from pico.capabilities.base import RiskTier
from pico.capabilities.homeassistant.ha_actuation import (
    HomeAssistantClimateFanModeActuationCapability,
    HomeAssistantClimateFanModeActuationInput,
)
from pico.capabilities.registry import CapabilityRegistry, registry
from pico.core.config import settings
from pico.core.errors import AuthorizationError, ValidationError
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
from pico.models.tool_execution import ToolExecution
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
    """P7.4.2.6 settings default to disabled and empty allowlist."""
    from pico.core.config import Settings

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
        '{"climate.living_room_thermostat": ["high*"]}',
        '{"climate.living_room_thermostat": ["high mode"]}',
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


def test_generic_tools_executions_and_direct_submit_fail_closed(client: TestClient, db_session: Session) -> None:
    """Generic /api/tools/executions and direct ToolExecutionEngine.submit() without trusted snapshot fail closed."""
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
    with pytest.raises(ValidationError, match="authoritative server-side inspection"):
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
    test_engine: Engine, monkeypatch: pytest.MonkeyPatch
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

        # 4. Claim vs invalidation race across separate sessions
        with SessionLocalTest() as s_race:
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
            app_race = e_race.approve(ex_race.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
            race_barrier = threading.Barrier(2)

            def _claim() -> ToolExecution | None:
                with SessionLocalTest() as sc:
                    race_barrier.wait(timeout=5.0)
                    return ToolExecutionRepository(sc).claim_for_execution(
                        execution_id=app_race.id,
                        expected_digest=app_race.input_digest,
                        expected_input=dict(app_race.input_json),
                        expected_approval_digest=app_race.approval_input_digest,
                        is_consequential=True,
                        metadata_json={"dispatch_consumed": True},
                    )

            def _inv() -> ToolExecution | None:
                with SessionLocalTest() as si:
                    race_barrier.wait(timeout=5.0)
                    return ToolExecutionRepository(si).invalidate_queued_approval_atomically(
                        execution_id=app_race.id,
                        expected_digest=app_race.input_digest,
                        expected_approval_digest=app_race.approval_input_digest,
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
