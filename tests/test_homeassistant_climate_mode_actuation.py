import asyncio
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from pico.capabilities.base import RiskTier
from pico.capabilities.homeassistant.ha_actuation import (
    HomeAssistantClimateModeActuationCapability,
    HomeAssistantClimateModeActuationInput,
)
from pico.capabilities.registry import CapabilityRegistry, registry
from pico.core.config import settings
from pico.core.errors import AuthorizationError, ValidationError
from pico.homeassistant.actuation import (
    HomeAssistantClimateActuationService,
    validate_climate_mode_actuation_preconditions,
)
from pico.homeassistant.client import HomeAssistantClient
from pico.homeassistant.climate import (
    HomeAssistantClimateService,
    compute_climate_mode_allowlist_digest,
    trusted_climate_mode_snapshot,
    validate_climate_mode_allowlist,
)
from pico.homeassistant.contracts import (
    ClimateModePlan,
    HomeAssistantConnectionError,
)
from pico.models.tool_execution import ToolExecution
from pico.repositories.event_ledger_repo import EventLedgerRepository
from pico.repositories.tool_execution_repo import ToolExecutionRepository
from pico.schemas.workflow import StepDefinition, WorkflowCreate
from pico.services.execution_engine import ToolExecutionEngine, compute_input_digest
from pico.workflow.synthesis_service import WorkflowSynthesisService
from pico.workflow.validator import validate_workflow_graph

TEST_CLIMATE_A = "climate.living_room_thermostat"
TEST_CLIMATE_B = "climate.bedroom_ac"
DEFAULT_CLIMATE_ALLOWLIST = [TEST_CLIMATE_A, TEST_CLIMATE_B]
DEFAULT_MODE_ALLOWLIST = {
    TEST_CLIMATE_A: ["heat", "cool", "off"],
    TEST_CLIMATE_B: ["cool", "off"],
}
MOCK_BASE_URL = "http://127.0.0.1:8123"
MOCK_TOKEN = "valid_test_token_climate_mode_actuation"
MOCK_APPROVAL_SECRET = "valid_climate_mode_secret_token"


@pytest.fixture(autouse=True)
def configure_climate_mode_actuation_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default fixture for P7.4.2.5 tests: HA enabled and HVAC mode actuation configured."""
    monkeypatch.setattr(settings, "HOME_ASSISTANT_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_BASE_URL", MOCK_BASE_URL)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_ACCESS_TOKEN", MOCK_TOKEN)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_ACTUATION_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED", True)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_ALLOWLIST", json.dumps(DEFAULT_CLIMATE_ALLOWLIST))
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST", json.dumps(DEFAULT_MODE_ALLOWLIST))
    monkeypatch.setattr(settings, "HOME_ASSISTANT_ACTUATION_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_VERIFICATION_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(settings, "HOME_ASSISTANT_VERIFICATION_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(settings, "APPROVAL_SECRET_TOKEN", MOCK_APPROVAL_SECRET)


def make_mock_climate_mode_transport(
    initial_state: str = "heat",
    hvac_modes: Any = None,
    post_status: int = 200,
    timeout_on_post: bool = False,
    mutate_state_on_post: bool = True,
    override_post_verify_state: str | None = None,
    include_hvac_modes_attr: bool = True,
    entity_id: str = TEST_CLIMATE_A,
    not_found: bool = False,
) -> tuple[httpx.MockTransport, dict[str, Any]]:
    """Build an in-memory mock Home Assistant HTTP transport for HVAC mode tests."""
    if hvac_modes is None and include_hvac_modes_attr:
        hvac_modes = ["heat", "cool", "off", "fan_only"]

    attrs: dict[str, Any] = {
        "friendly_name": "Living Room Thermostat",
        "current_temperature": 21.0,
        "temperature": 22.0,
        "min_temp": 16.0,
        "max_temp": 30.0,
        "target_temp_step": 0.5,
        "supported_features": 1,
        "unit_of_measurement": "°C",
    }
    if include_hvac_modes_attr:
        attrs["hvac_modes"] = hvac_modes

    state_box: dict[str, Any] = {
        "entity_id": entity_id,
        "state": initial_state,
        "attributes": attrs,
        "get_calls": [],
        "mutation_calls": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/api/states/{entity_id}":
            state_box["get_calls"].append(str(request.url))
            if not_found:
                return httpx.Response(404, json={"message": "Entity not found."})
            return httpx.Response(
                200,
                json={
                    "entity_id": state_box["entity_id"],
                    "state": state_box["state"],
                    "attributes": state_box["attributes"],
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
                raise httpx.ReadTimeout("Simulated timeout waiting for HA service call")
            if post_status >= 400:
                return httpx.Response(post_status, json={"message": "HA error"})
            if mutate_state_on_post and request.url.path == "/api/services/climate/set_hvac_mode":
                state_box["state"] = override_post_verify_state or body.get("hvac_mode", state_box["state"])
            elif override_post_verify_state is not None:
                state_box["state"] = override_post_verify_state
            return httpx.Response(200, json=[])

        return httpx.Response(404, json={"message": "Not found"})

    return httpx.MockTransport(handler), state_box


# =====================================================================
# 1. Default-Disabled & Independent Safety Gates
# =====================================================================


def test_mode_actuation_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED defaults to False and blocks actuation."""
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED", False)
    with pytest.raises(AuthorizationError, match="HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED=true"):
        validate_climate_mode_actuation_preconditions(TEST_CLIMATE_A, "cool")


@pytest.mark.parametrize(
    "setting_name,bad_value",
    [
        ("HOME_ASSISTANT_ENABLED", False),
        ("HOME_ASSISTANT_ACTUATION_ENABLED", False),
        ("HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED", False),
        ("HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED", False),
        ("HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED", False),
        ("HOME_ASSISTANT_ACCESS_TOKEN", ""),
        ("APPROVAL_SECRET_TOKEN", ""),
    ],
)
def test_each_independent_safety_gate_blocks_mode_actuation(
    monkeypatch: pytest.MonkeyPatch, setting_name: str, bad_value: Any
) -> None:
    """Disabling any single required gate fails closed."""
    monkeypatch.setattr(settings, setting_name, bad_value)
    with pytest.raises(AuthorizationError):
        validate_climate_mode_actuation_preconditions(TEST_CLIMATE_A, "cool")


# =====================================================================
# 2. Strict Configuration & Allowlist Validation
# =====================================================================


@pytest.mark.parametrize(
    "bad_config",
    [
        "{}",
        "",
        "not-json",
        "[]",
        '{"climate.living_room_thermostat": []}',
        '{"climate.living_room_thermostat": ["heat", "heat"]}',
        '{"climate.living_room_thermostat": [" heat"]}',
        '{"climate.living_room_thermostat": ["heat*"]}',
        '{"climate.living_room_thermostat": [123]}',
        '{"climate.living_room_thermostat": ["heat"], "climate.living_room_thermostat": ["cool"]}',
    ],
)
def test_missing_or_malformed_mode_allowlist_fails_closed(monkeypatch: pytest.MonkeyPatch, bad_config: str) -> None:
    """Empty, malformed, duplicate, or invalid mode allowlist configurations fail closed."""
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST", bad_config)
    with pytest.raises(ValidationError):
        validate_climate_mode_allowlist()


@pytest.mark.parametrize(
    "bad_entity",
    [
        "climate.*",
        "climate.living_*",
        "climate.living_?",
        "climate.living/room",
        "light.living_room",
        " climate.living_room_thermostat",
        "climate.living_room_thermostat ",
        "",
    ],
)
def test_wildcard_prefix_and_non_climate_entities_rejected(bad_entity: str) -> None:
    """Wildcards, prefixes, non-climate domains, and whitespace-padded entity IDs are rejected."""
    with pytest.raises(ValidationError):
        validate_climate_mode_actuation_preconditions(bad_entity, "cool")


def test_entity_in_mode_allowlist_must_belong_to_climate_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entity configured in mode allowlist but missing from HOME_ASSISTANT_CLIMATE_ALLOWLIST fails closed."""
    monkeypatch.setattr(
        settings,
        "HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST",
        json.dumps({"climate.unregistered_unit": ["heat", "cool"]}),
    )
    with pytest.raises(ValidationError, match="HOME_ASSISTANT_CLIMATE_ALLOWLIST"):
        validate_climate_mode_allowlist()


def test_entity_not_in_mode_allowlist_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Entity in HOME_ASSISTANT_CLIMATE_ALLOWLIST but omitted from mode allowlist is rejected."""
    monkeypatch.setattr(
        settings,
        "HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST",
        json.dumps({TEST_CLIMATE_A: ["heat", "cool"]}),
    )
    with pytest.raises(ValidationError, match="HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST"):
        validate_climate_mode_actuation_preconditions(TEST_CLIMATE_B, "cool")


def test_mode_not_in_server_allowlist_rejected() -> None:
    """Mode advertised by HA (e.g. fan_only) but omitted from server allowlist is rejected."""
    with pytest.raises(ValidationError, match="not permitted"):
        validate_climate_mode_actuation_preconditions(TEST_CLIMATE_A, "fan_only")


# =====================================================================
# 3. Read-Only Mode Planning (Zero Mutations)
# =====================================================================


@pytest.mark.anyio
async def test_mode_planner_ready_produces_zero_mutations() -> None:
    """Read-only mode planner returns ready plan with is_mutation_performed=False and zero POSTs."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        ro_client = HomeAssistantClient(http_client=http_client)
        climate_service = HomeAssistantClimateService(readonly_client=ro_client)
        plan = await climate_service.assess_mode_feasibility(TEST_CLIMATE_A, "cool")

        assert isinstance(plan, ClimateModePlan)
        assert plan.entity_id == TEST_CLIMATE_A
        assert plan.current_hvac_mode == "heat"
        assert plan.requested_hvac_mode == "cool"
        assert plan.hvac_modes == ["heat", "cool", "off", "fan_only"]
        assert plan.mode_authorized is True
        assert plan.readiness_status == "ready"
        assert plan.is_feasible is True
        assert plan.is_mutation_needed is True
        assert plan.is_mutation_performed is False
        assert plan.physical_device_connectivity_claimed is False
        assert len(plan.input_digest) == 64
        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_mode_planner_distinguishes_all_readiness_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Planner distinguishes already_satisfied, disabled, not_allowlisted, mode_not_permitted,
    mode_unsupported, state_unavailable, state_unknown, and metadata_invalid."""
    # already_satisfied
    t_ok, box_ok = make_mock_climate_mode_transport(initial_state="cool")
    async with httpx.AsyncClient(transport=t_ok) as hc:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=hc))
        p = await svc.assess_mode_feasibility(TEST_CLIMATE_A, "cool")
        assert p.readiness_status == "already_satisfied"
        assert p.is_feasible is True
        assert p.is_mutation_needed is False
        assert p.is_mutation_performed is False
        assert len(box_ok["mutation_calls"]) == 0

    # mode_not_permitted (in HA hvac_modes, not in server allowlist)
    async with httpx.AsyncClient(transport=t_ok) as hc:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=hc))
        p = await svc.assess_mode_feasibility(TEST_CLIMATE_A, "fan_only")
        assert p.readiness_status == "mode_not_permitted"
        assert p.mode_authorized is False
        assert p.is_mutation_needed is False

    # mode_unsupported (in server allowlist, not advertised by live entity)
    t_unsup, _ = make_mock_climate_mode_transport(initial_state="heat", hvac_modes=["heat", "off"])
    async with httpx.AsyncClient(transport=t_unsup) as hc:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=hc))
        p = await svc.assess_mode_feasibility(TEST_CLIMATE_A, "cool")
        assert p.readiness_status == "mode_unsupported"
        assert p.mode_authorized is True
        assert p.is_mutation_needed is False

    # state_unavailable
    t_unavail, _ = make_mock_climate_mode_transport(initial_state="unavailable")
    async with httpx.AsyncClient(transport=t_unavail) as hc:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=hc))
        p = await svc.assess_mode_feasibility(TEST_CLIMATE_A, "cool")
        assert p.readiness_status == "state_unavailable"

    # state_unknown
    t_unk, _ = make_mock_climate_mode_transport(initial_state="unknown")
    async with httpx.AsyncClient(transport=t_unk) as hc:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=hc))
        p = await svc.assess_mode_feasibility(TEST_CLIMATE_A, "cool")
        assert p.readiness_status == "state_unknown"

    # metadata_invalid (missing hvac_modes, malformed hvac_modes, inconsistent state)
    for bad_modes in [None, [], ["heat", 123], ["heat", "heat"], ["cool", "off"]]:
        t_bad, _ = make_mock_climate_mode_transport(
            initial_state="heat",
            hvac_modes=bad_modes,
            include_hvac_modes_attr=bad_modes is not None,
        )
        async with httpx.AsyncClient(transport=t_bad) as hc:
            svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=hc))
            p = await svc.assess_mode_feasibility(TEST_CLIMATE_A, "cool")
            assert p.readiness_status == "metadata_invalid"

    # not_allowlisted
    async with httpx.AsyncClient(transport=t_ok) as hc:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=hc))
        p = await svc.assess_mode_feasibility("climate.other_unit", "cool")
        assert p.readiness_status == "not_allowlisted"

    # disabled
    monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED", False)
    async with httpx.AsyncClient(transport=t_ok) as hc:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=hc))
        p = await svc.assess_mode_feasibility(TEST_CLIMATE_A, "cool")
        assert p.readiness_status == "disabled"


# =====================================================================
# 4. Capability Schema, Untrusted Input Rejection & Approval Engine
# =====================================================================


def test_capability_metadata_contract() -> None:
    """Registered capability enforces HIGH risk, consequential=True, max_retries=0, idempotent=False."""
    cap = registry.get("homeassistant.allowlisted_climate_mode_actuate")
    assert cap.metadata.risk_tier == RiskTier.HIGH
    assert cap.metadata.consequential is True
    assert cap.metadata.required_permission == "homeassistant:actuate"
    assert cap.metadata.idempotent is False
    assert cap.metadata.max_retries == 0


@pytest.mark.parametrize(
    "untrusted_field,untrusted_value",
    [
        ("allowlist", [TEST_CLIMATE_A]),
        ("mode_allowlist", {TEST_CLIMATE_A: ["fan_only"]}),
        ("hvac_modes", ["heat", "cool", "fan_only"]),
        ("current_hvac_mode", "heat"),
        ("service", "climate.turn_on"),
        ("payload", {"entity_id": TEST_CLIMATE_A}),
        ("permission", "homeassistant:actuate"),
        ("approver", "model@pico.local"),
        ("input_digest", "forged_digest"),
        ("unknown_extra_field", "bad"),
    ],
)
def test_input_schema_rejects_untrusted_caller_fields(untrusted_field: str, untrusted_value: Any) -> None:
    """Pydantic input model with extra='forbid' rejects untrusted overrides and metadata injection."""
    valid_digest = compute_climate_mode_allowlist_digest(
        TEST_CLIMATE_A,
        DEFAULT_MODE_ALLOWLIST[TEST_CLIMATE_A],
    )
    with pytest.raises((PydanticValidationError, ValueError)) as exc_info:
        HomeAssistantClimateModeActuationInput(
            target_entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            bound_capability_id="homeassistant.allowlisted_climate_mode_actuate",
            bound_capability_version="1.0.0",
            expected_mode_allowlist_digest=valid_digest,
            expected_current_hvac_mode="heat",
            expected_hvac_modes=["heat", "cool", "off", "fan_only"],
            **{untrusted_field: untrusted_value},
        )
    assert untrusted_field in str(exc_info.value)


def test_prepare_input_rejects_tampered_digest_or_capability_metadata() -> None:
    """prepare_input rejects caller-supplied server-bound fields regardless of value."""
    cap = HomeAssistantClimateModeActuationCapability()
    with pytest.raises(ValidationError, match="expected_mode_allowlist_digest"):
        cap.prepare_input(
            {
                "target_entity_id": TEST_CLIMATE_A,
                "target_hvac_mode": "cool",
                "expected_mode_allowlist_digest": "forged_digest_123",
            }
        )
    with pytest.raises(ValidationError, match="bound_capability_id"):
        cap.prepare_input(
            {
                "target_entity_id": TEST_CLIMATE_A,
                "target_hvac_mode": "cool",
                "bound_capability_id": "homeassistant.other",
            }
        )
    with pytest.raises(ValidationError, match="expected_current_hvac_mode"):
        cap.prepare_input(
            {
                "target_entity_id": TEST_CLIMATE_A,
                "target_hvac_mode": "cool",
                "expected_current_hvac_mode": "heat",
            }
        )


def test_proposal_remains_awaiting_approval_and_blocks_without_approval(db_session: Session) -> None:
    """Submitting consequential mode actuation with server snapshot creates awaiting_approval execution."""
    engine = ToolExecutionEngine(db_session, registry)
    with trusted_climate_mode_snapshot(
        entity_id=TEST_CLIMATE_A,
        target_hvac_mode="cool",
        current_hvac_mode="heat",
        hvac_modes=["heat", "cool", "off", "fan_only"],
    ):
        execution = engine.submit(
            capability_id="homeassistant.allowlisted_climate_mode_actuate",
            input_data={
                "target_entity_id": TEST_CLIMATE_A,
                "target_hvac_mode": "cool",
                "reason": "Switch to cooling",
            },
            caller_permissions={"homeassistant:actuate"},
        )
    assert execution.status == "awaiting_approval"
    assert execution.input_json["expected_mode_allowlist_digest"] is not None
    assert execution.input_json["expected_current_hvac_mode"] == "heat"
    assert execution.input_json["expected_hvac_modes"] == ["heat", "cool", "off", "fan_only"]
    assert execution.input_json["bound_capability_id"] == "homeassistant.allowlisted_climate_mode_actuate"
    assert execution.input_json["bound_capability_version"] == "1.0.0"


@pytest.mark.anyio
async def test_untrusted_caller_cannot_execute_without_permission(db_session: Session) -> None:
    """Caller lacking homeassistant:actuate permission is rejected."""
    engine = ToolExecutionEngine(db_session, registry)
    with trusted_climate_mode_snapshot(
        entity_id=TEST_CLIMATE_A,
        target_hvac_mode="cool",
        current_hvac_mode="heat",
        hvac_modes=["heat", "cool", "off", "fan_only"],
    ):
        with pytest.raises(AuthorizationError, match="homeassistant:actuate"):
            engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={
                    "target_entity_id": TEST_CLIMATE_A,
                    "target_hvac_mode": "cool",
                },
                caller_permissions={"homeassistant:read"},
            )


@pytest.mark.anyio
async def test_tampered_digest_invalidates_approval(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tampering with execution digest after approval fails closed with zero mutations."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            execution = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(execution.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        repo = ToolExecutionRepository(db_session)
        rec = repo.get_by_id(execution.id)
        assert rec is not None
        rec.input_digest = "tampered_mode_digest_99999"
        db_session.commit()

        with pytest.raises(AuthorizationError, match="Approval invalidated"):
            await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})

        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_changed_server_mode_allowlist_invalidates_approval(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST after approval invalidates approval with zero mutations."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            execution = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(execution.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        # Modify server mode allowlist after approval
        modified = {
            TEST_CLIMATE_A: ["heat", "cool", "off", "dry"],
            TEST_CLIMATE_B: ["cool", "off"],
        }
        monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST", json.dumps(modified))

        with pytest.raises(AuthorizationError, match="modified after approval was granted"):
            await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})

        assert len(state_box["mutation_calls"]) == 0
        events = EventLedgerRepository(db_session).list_events(execution_id=execution.id)
        assert any(e.event_type == "authorization_denied" for e in events)


# =====================================================================
# 5. Pre-Dispatch Verification, Dispatch, Replay, Timeout & Read-After-Write
# =====================================================================


@pytest.mark.anyio
async def test_stale_current_state_blocks_dispatch(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """If entity current HVAC mode changed between proposal and dispatch, dispatch fails closed."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="off")
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            execution = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={
                    "target_entity_id": TEST_CLIMATE_A,
                    "target_hvac_mode": "cool",
                },
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(execution.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        result_exec = await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})
        assert result_exec.status == "failed"
        assert result_exec.output_json is not None
        assert result_exec.output_json["dispatch_status"] == "blocked_precondition"
        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_already_satisfied_skips_mutation_and_verifies(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When entity is already in target_hvac_mode, zero mutation requests are sent."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="cool")
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="cool",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            execution = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(execution.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        completed = await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})
        assert completed.status == "succeeded"
        assert completed.output_json["dispatch_status"] == "already_satisfied"
        assert completed.output_json["verification_status"] == "verified"
        assert completed.output_json["physical_device_connectivity_claimed"] is False
        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_successful_dispatch_and_independent_verification_and_redacted_ledger(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end execution sends one climate.set_hvac_mode call, verifies state, and logs redacted ledger events."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            execution = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(execution.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        completed = await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})
        assert completed.status == "succeeded"
        assert completed.verification_status == "passed"
        assert completed.output_json["dispatch_status"] == "accepted"
        assert completed.output_json["verification_status"] == "verified"
        assert completed.output_json["reported_hvac_mode"] == "cool"
        assert completed.output_json["physical_device_connectivity_claimed"] is False

        # Exactly one POST /api/services/climate/set_hvac_mode with exact payload
        assert len(state_box["mutation_calls"]) == 1
        call = state_box["mutation_calls"][0]
        assert call["path"] == "/api/services/climate/set_hvac_mode"
        assert call["body"] == {"entity_id": TEST_CLIMATE_A, "hvac_mode": "cool"}

        # Ledger audit events exist and contain zero credentials
        events = EventLedgerRepository(db_session).list_events(execution_id=execution.id)
        assert len(events) >= 4
        serialized_ledger = json.dumps([e.payload_json for e in events])
        assert MOCK_TOKEN not in serialized_ledger
        assert MOCK_APPROVAL_SECRET not in serialized_ledger


@pytest.mark.anyio
async def test_timeout_never_retries_and_reports_uncertain_outcome(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timeout on dispatch never retries and reports timeout_uncertain + verification failure when state unchanged."""
    transport, state_box = make_mock_climate_mode_transport(
        initial_state="heat",
        timeout_on_post=True,
        mutate_state_on_post=False,
    )
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            execution = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(execution.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        failed = await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})
        assert failed.status == "verification_failed"
        assert failed.verification_status == "failed"
        assert failed.output_json["dispatch_status"] == "timeout_uncertain"
        assert failed.output_json["physical_device_connectivity_claimed"] is False
        assert failed.verification_details_json["physical_device_connectivity_claimed"] is False
        assert len(state_box["mutation_calls"]) == 1


@pytest.mark.anyio
async def test_verification_fails_on_mismatch_or_unavailable_state(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 200 acceptance does not pass verification if read-after-write state mismatches or becomes unavailable."""
    for bad_post_state in ("heat", "unavailable", "unknown"):
        transport, state_box = make_mock_climate_mode_transport(
            initial_state="heat",
            mutate_state_on_post=False,
            override_post_verify_state=bad_post_state,
        )
        async with httpx.AsyncClient(transport=transport) as http_client:
            act_service = HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=http_client),
                http_client=http_client,
            )
            custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
            monkeypatch.setattr(
                registry,
                "_capabilities",
                {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
            )

            engine = ToolExecutionEngine(db_session, registry)
            with trusted_climate_mode_snapshot(
                entity_id=TEST_CLIMATE_A,
                target_hvac_mode="cool",
                current_hvac_mode="heat",
                hvac_modes=["heat", "cool", "off", "fan_only"],
            ):
                execution = engine.submit(
                    capability_id="homeassistant.allowlisted_climate_mode_actuate",
                    input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                    caller_permissions={"homeassistant:actuate"},
                )
            engine.approve(execution.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

            failed = await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})
            assert failed.status == "verification_failed"
            assert failed.verification_status == "failed"
            assert failed.verification_details_json["physical_device_connectivity_claimed"] is False
            assert len(state_box["mutation_calls"]) == 1


@pytest.mark.anyio
async def test_replay_prevention_blocks_duplicate_dispatch() -> None:
    """Dispatching the same execution_id twice raises AuthorizationError and sends only 1 mutation."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        res1 = await service.dispatch_mode_actuation(
            target_entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            execution_id="exec_mode_replay_001",
        )
        assert res1["dispatched"] is True
        assert len(state_box["mutation_calls"]) == 1

        with pytest.raises(AuthorizationError, match="already been dispatched"):
            await service.dispatch_mode_actuation(
                target_entity_id=TEST_CLIMATE_A,
                target_hvac_mode="cool",
                execution_id="exec_mode_replay_001",
            )
        assert len(state_box["mutation_calls"]) == 1


# =====================================================================
# 6. REST API Endpoints & Capability Isolation
# =====================================================================


def test_api_mode_plan_propose_and_execution_isolation(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """REST endpoints enforce auth, extra='forbid', read-only planning, awaiting_approval, and capability isolation."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")

    # Patch HomeAssistantClient used by HomeAssistantClimateService so API calls hit mock transport
    orig_init = HomeAssistantClient.__init__

    def patched_init(self: HomeAssistantClient, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("http_client", httpx.AsyncClient(transport=transport))
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(HomeAssistantClient, "__init__", patched_init)

    # 1. Read-only plan endpoint performs zero mutations
    plan_resp = client.post(
        "/api/homeassistant/climate/mode/plan",
        json={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
    )
    assert plan_resp.status_code == 200
    plan_data = plan_resp.json()
    assert plan_data["readiness_status"] == "ready"
    assert plan_data["is_mutation_performed"] is False
    assert plan_data["current_hvac_mode"] == "heat"
    assert len(state_box["mutation_calls"]) == 0

    # 2. Propose endpoint rejects missing/bad token (no loopback bypass)
    assert (
        client.post(
            "/api/homeassistant/climate/mode/propose",
            json={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/homeassistant/climate/mode/propose",
            headers={"X-Pico-Approval-Token": "wrong_token"},
            json={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
        ).status_code
        == 403
    )

    # 3. Propose endpoint rejects caller-supplied untrusted fields (extra='forbid')
    for bad_extra in [
        {"mode_allowlist": {TEST_CLIMATE_A: ["fan_only"]}},
        {"hvac_modes": ["heat", "cool"]},
        {"expected_current_hvac_mode": "heat"},
        {"service": "climate.turn_on"},
        {"input_digest": "abc"},
    ]:
        bad_resp = client.post(
            "/api/homeassistant/climate/mode/propose",
            headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
            json={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool", **bad_extra},
        )
        assert bad_resp.status_code == 422

    # 4. Valid propose creates awaiting_approval execution bound to observed current mode
    propose_resp = client.post(
        "/api/homeassistant/climate/mode/propose",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
        json={
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "reason": "Switch to cooling mode",
        },
    )
    assert propose_resp.status_code == 201
    prop_data = propose_resp.json()
    assert prop_data["capability_id"] == "homeassistant.allowlisted_climate_mode_actuate"
    assert prop_data["status"] == "awaiting_approval"
    assert prop_data["input_data"]["expected_current_hvac_mode"] == "heat"
    assert len(state_box["mutation_calls"]) == 0

    mode_exec_id = prop_data["id"]

    # 5. Execution status endpoint enforces auth and capability ID isolation
    assert client.get(f"/api/homeassistant/climate/mode/execution/{mode_exec_id}").status_code == 403
    status_resp = client.get(
        f"/api/homeassistant/climate/mode/execution/{mode_exec_id}",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
    )
    assert status_resp.status_code == 200
    assert status_resp.json()["id"] == mode_exec_id

    # Create a single-setpoint execution and verify mode status endpoint refuses to expose it
    sp_resp = client.post(
        "/api/homeassistant/climate/propose",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
        json={"target_entity_id": TEST_CLIMATE_A, "target_temperature": 22.0},
    )
    assert sp_resp.status_code == 201
    sp_exec_id = sp_resp.json()["id"]

    isolated_resp = client.get(
        f"/api/homeassistant/climate/mode/execution/{sp_exec_id}",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
    )
    assert isolated_resp.status_code == 404


# =====================================================================
# 7. Trusted Snapshot Boundary & Adversarial Regression Tests
# =====================================================================


@pytest.mark.parametrize(
    "forged_input",
    [
        {"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "expected_current_hvac_mode": "heat",
        },
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "expected_hvac_modes": ["heat", "cool", "off"],
        },
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "expected_current_hvac_mode": "heat",
            "expected_hvac_modes": ["heat", "cool", "off"],
        },
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "expected_current_hvac_mode": None,
            "expected_hvac_modes": None,
        },
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "trusted": True,
        },
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "_trusted": True,
        },
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "provenance": "server",
        },
    ],
)
def test_generic_tools_executions_api_cannot_submit_mode_actuation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, forged_input: dict[str, Any]
) -> None:
    """POST /api/tools/executions cannot omit, null, or forge observation snapshots."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    orig_init = HomeAssistantClient.__init__

    def patched_init(self: HomeAssistantClient, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("http_client", httpx.AsyncClient(transport=transport))
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(HomeAssistantClient, "__init__", patched_init)

    resp = client.post(
        "/api/tools/executions",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
        json={
            "capability_id": "homeassistant.allowlisted_climate_mode_actuate",
            "input_data": forged_input,
            "metadata": {"trusted": True, "provenance": "server"},
        },
    )
    assert resp.status_code in (400, 422)
    assert len(state_box["mutation_calls"]) == 0


@pytest.mark.parametrize(
    "bad_input",
    [
        {"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "expected_current_hvac_mode": "heat",
            "expected_hvac_modes": ["heat", "cool", "off"],
        },
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "expected_current_hvac_mode": None,
            "expected_hvac_modes": None,
        },
        {
            "target_entity_id": TEST_CLIMATE_A,
            "target_hvac_mode": "cool",
            "trusted": True,
        },
    ],
)
def test_direct_engine_submit_without_trusted_snapshot_fails_closed(
    db_session: Session, bad_input: dict[str, Any]
) -> None:
    """Direct ToolExecutionEngine.submit() and workflow-style metadata cannot bypass snapshot binding."""
    engine = ToolExecutionEngine(db_session, registry)
    with pytest.raises(ValidationError):
        engine.submit(
            capability_id="homeassistant.allowlisted_climate_mode_actuate",
            input_data=bad_input,
            caller_permissions={"homeassistant:actuate"},
            metadata={"trusted": True, "source": "workflow"},
        )


@pytest.mark.anyio
async def test_dedicated_propose_binds_server_snapshot_into_digest_and_blocks_untrustworthy_states(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dedicated proposal route binds exact observed mode and hvac_modes into input_digest
    and fails closed on untrustworthy states."""
    transport, state_box = make_mock_climate_mode_transport(
        initial_state="heat",
        hvac_modes=["heat", "cool", "off", "fan_only"],
    )
    orig_init = HomeAssistantClient.__init__

    def patched_init(self: HomeAssistantClient, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("http_client", httpx.AsyncClient(transport=transport))
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(HomeAssistantClient, "__init__", patched_init)

    resp = client.post(
        "/api/homeassistant/climate/mode/propose",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
        json={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["status"] == "awaiting_approval"
    assert data["input_data"]["expected_current_hvac_mode"] == "heat"
    assert data["input_data"]["expected_hvac_modes"] == ["heat", "cool", "off", "fan_only"]
    assert data["input_digest"] == compute_input_digest(data["input_data"])
    assert len(state_box["mutation_calls"]) == 0

    # Untrustworthy observations (unavailable, unknown, unsupported mode) fail closed on propose
    for bad_state, bad_modes in [
        ("unavailable", ["heat", "cool", "off"]),
        ("unknown", ["heat", "cool", "off"]),
        ("heat", ["heat", "off"]),
    ]:
        t_bad, box_bad = make_mock_climate_mode_transport(initial_state=bad_state, hvac_modes=bad_modes)

        def patched_bad_init(
            self: HomeAssistantClient, *args: Any, _t: httpx.MockTransport = t_bad, **kwargs: Any
        ) -> None:
            kwargs.setdefault("http_client", httpx.AsyncClient(transport=_t))
            orig_init(self, *args, **kwargs)

        monkeypatch.setattr(HomeAssistantClient, "__init__", patched_bad_init)
        bad_resp = client.post(
            "/api/homeassistant/climate/mode/propose",
            headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
            json={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
        )
        assert bad_resp.status_code in (400, 422)
        assert len(box_bad["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_stale_advertised_hvac_modes_blocks_dispatch(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If advertised hvac_modes changes after proposal creation, execution fails closed before mutation."""
    transport, state_box = make_mock_climate_mode_transport(
        initial_state="heat",
        hvac_modes=["heat", "cool", "off"],
    )
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            execution = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(execution.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        result_exec = await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})
        assert result_exec.status == "failed"
        assert result_exec.output_json is not None
        assert result_exec.output_json["dispatch_status"] == "blocked_precondition"
        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_corrupted_or_null_persisted_snapshot_fails_closed(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A null, missing, or malformed persisted snapshot in execution.input_json fails closed before dispatch."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            execution = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(execution.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        # Corrupt persisted snapshot to None (simulating bypass/tampering)
        repo = ToolExecutionRepository(db_session)
        rec = repo.get_by_id(execution.id)
        assert rec is not None
        rec.input_json = {**rec.input_json, "expected_current_hvac_mode": None}
        db_session.commit()

        with pytest.raises((AuthorizationError, ValidationError)):
            await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})
        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "gate_name",
    [
        "HOME_ASSISTANT_ENABLED",
        "HOME_ASSISTANT_CLIMATE_AWARENESS_ENABLED",
        "HOME_ASSISTANT_ACTUATION_ENABLED",
        "HOME_ASSISTANT_CLIMATE_ACTUATION_ENABLED",
        "HOME_ASSISTANT_CLIMATE_MODE_ACTUATION_ENABLED",
    ],
)
async def test_mode_planner_enforces_every_required_parent_gate(
    monkeypatch: pytest.MonkeyPatch, gate_name: str
) -> None:
    """assess_mode_feasibility returns disabled with explicit reason when any required gate is False."""
    monkeypatch.setattr(settings, gate_name, False)
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        svc = HomeAssistantClimateService(readonly_client=HomeAssistantClient(http_client=http_client))
        plan = await svc.assess_mode_feasibility(TEST_CLIMATE_A, "cool")
        assert plan.readiness_status == "disabled"
        assert plan.is_feasible is False
        assert plan.is_mutation_needed is False
        assert plan.is_mutation_performed is False
        assert any(gate_name in reason for reason in plan.reasons)
        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_central_execution_gate_rejects_missing_approval_secret_before_claim(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Central ExecutionEngine physical-actuation gate rejects missing APPROVAL_SECRET_TOKEN before DB claim."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            execution = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        approved = engine.approve(
            execution.id,
            approver="operator@pico.local",
            approval_token=MOCK_APPROVAL_SECRET,
        )
        assert approved.status == "queued"

        # Unset APPROVAL_SECRET_TOKEN after approval but before ExecutionEngine.execute()
        monkeypatch.setattr(settings, "APPROVAL_SECRET_TOKEN", "")
        with pytest.raises(AuthorizationError):
            await engine.execute(execution.id, caller_permissions={"homeassistant:actuate"})

        # Verify central gate rejected BEFORE DB atomic claim
        repo = ToolExecutionRepository(db_session)
        rec = repo.get_by_id(execution.id)
        assert rec is not None
        assert rec.status == "queued"
        metadata = rec.metadata_json or {}
        assert not metadata.get("dispatch_consumed")
        assert not metadata.get("dispatched_at")

        ledger_events = EventLedgerRepository(db_session).list_events(execution_id=execution.id)
        denied_events = [e for e in ledger_events if e.event_type == "authorization_denied"]
        assert len(denied_events) >= 1
        assert "Physical actuation dispatch rejected" in (denied_events[-1].payload_json or {}).get("reason", "")
        assert len(state_box["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_mode_actuation_concurrent_atomic_claims(monkeypatch: pytest.MonkeyPatch, test_engine: Engine) -> None:
    """Concurrent ExecutionEngine.execute() calls on separate sessions allow at most one atomic claim and dispatch."""
    SessionLocalTest = sessionmaker(bind=test_engine, autocommit=False, autoflush=False)
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")

    async with httpx.AsyncClient(transport=transport) as http_client:
        ro_client = HomeAssistantClient(http_client=http_client)
        service1 = HomeAssistantClimateActuationService(readonly_client=ro_client, http_client=http_client)
        service2 = HomeAssistantClimateActuationService(readonly_client=ro_client, http_client=http_client)
        assert service1._dispatched_executions is not service2._dispatched_executions

        reg1 = CapabilityRegistry()
        reg1.register(HomeAssistantClimateModeActuationCapability(service=service1))
        reg2 = CapabilityRegistry()
        reg2.register(HomeAssistantClimateModeActuationCapability(service=service2))
        perms = {"homeassistant:actuate"}

        with SessionLocalTest() as session1, SessionLocalTest() as session2:
            engine1 = ToolExecutionEngine(session1, reg1)
            engine2 = ToolExecutionEngine(session2, reg2)

            with trusted_climate_mode_snapshot(
                entity_id=TEST_CLIMATE_A,
                target_hvac_mode="cool",
                current_hvac_mode="heat",
                hvac_modes=["heat", "cool", "off", "fan_only"],
            ):
                item = engine1.submit(
                    capability_id="homeassistant.allowlisted_climate_mode_actuate",
                    input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                    caller_permissions=perms,
                )
            approved = engine1.approve(
                item.id,
                approver="operator@pico.local",
                approval_token=MOCK_APPROVAL_SECRET,
            )
            assert approved.status == "queued"
            assert len(state_box["mutation_calls"]) == 0

            barrier = asyncio.Barrier(2)
            res1, res2 = await asyncio.gather(
                engine1.execute(item.id, caller_permissions=perms, claim_barrier=barrier),
                engine2.execute(item.id, caller_permissions=perms, claim_barrier=barrier),
                return_exceptions=True,
            )

            results = [res1, res2]
            succeeded = [r for r in results if isinstance(r, ToolExecution) and r.status == "succeeded"]
            failed = [r for r in results if isinstance(r, AuthorizationError)]

            assert len(succeeded) == 1, f"Expected exactly 1 succeeded, got {len(succeeded)}: {results}"
            assert succeeded[0].verification_status == "passed"
            assert succeeded[0].output_json is not None
            assert succeeded[0].output_json.get("verification_status") == "verified"
            assert succeeded[0].output_json.get("dispatch_status") == "accepted"

            assert len(failed) == 1, f"Expected exactly 1 AuthorizationError, got {len(failed)}: {results}"
            err_msg = str(failed[0]).lower()
            assert "could not be claimed" in err_msg or "concurrent dispatch conflict" in err_msg

            assert len(state_box["mutation_calls"]) == 1
            assert state_box["mutation_calls"][0]["body"] == {
                "entity_id": TEST_CLIMATE_A,
                "hvac_mode": "cool",
            }

            with SessionLocalTest() as verify_session:
                final_rec = ToolExecutionRepository(verify_session).get_by_id(item.id)
                assert final_rec is not None
                assert final_rec.status == "succeeded"
                assert (final_rec.metadata_json or {}).get("dispatch_consumed") is True
                events = [e.event_type for e in EventLedgerRepository(verify_session).list_events(execution_id=item.id)]
                assert "execution_started" in events
                assert "authorization_denied" in events
                assert "execution_succeeded" in events


# =====================================================================
# 8. Audit Remediation Regression Tests (Workflow, Replay, HTTP, Deadlines)
# =====================================================================


def test_workflow_synthesis_excludes_and_validator_rejects_mode_actuation(
    db_session: Session,
) -> None:
    """Dedicated HVAC mode capability stays registered but is excluded from workflow synthesis & rejected in graphs."""
    assert registry.has("homeassistant.allowlisted_climate_mode_actuate")

    synth = WorkflowSynthesisService(db_session, capability_registry=registry)
    prompt = synth._build_system_prompt()
    assert "homeassistant.allowlisted_climate_mode_actuate" not in prompt

    wf = WorkflowCreate(
        name="Forbidden HVAC mode workflow",
        steps=[
            StepDefinition(
                step_key="step_1",
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                capability_version="1.0.0",
                input_template={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
            )
        ],
    )
    with pytest.raises(ValidationError, match="dedicated-only capability"):
        validate_workflow_graph(wf, capability_registry=registry)


@pytest.mark.anyio
async def test_reordered_advertised_hvac_modes_allows_dispatch_while_added_blocks(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Equivalent reordered hvac_modes passes pre-dispatch check; added modes still block dispatch."""
    t_reordered, box_reordered = make_mock_climate_mode_transport(
        initial_state="heat",
        hvac_modes=["fan_only", "off", "cool", "heat"],
    )
    async with httpx.AsyncClient(transport=t_reordered) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            ex_ok = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex_ok.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        done = await engine.execute(ex_ok.id, caller_permissions={"homeassistant:actuate"})
        assert done.status == "succeeded"
        assert len(box_reordered["mutation_calls"]) == 1

    # Added mode blocks dispatch
    t_added, box_added = make_mock_climate_mode_transport(
        initial_state="heat",
        hvac_modes=["heat", "cool", "off", "fan_only", "dry"],
    )
    async with httpx.AsyncClient(transport=t_added) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            ex_bad = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex_bad.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        blocked = await engine.execute(ex_bad.id, caller_permissions={"homeassistant:actuate"})
        assert blocked.status == "failed"
        assert blocked.output_json["dispatch_status"] == "blocked_precondition"
        assert len(box_added["mutation_calls"]) == 0


@pytest.mark.anyio
async def test_concurrent_direct_service_dispatch_and_non_consumption_on_blocked_or_satisfied() -> None:
    """Concurrent direct service dispatches allow at most one POST; blocked/already_satisfied do not consume ID."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        # 1. Blocked/already_satisfied should not consume execution_id
        t_sat, box_sat = make_mock_climate_mode_transport(initial_state="cool")
        async with httpx.AsyncClient(transport=t_sat) as sat_client:
            sat_svc = HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=sat_client),
                http_client=sat_client,
            )
            sat_res = await sat_svc.dispatch_mode_actuation(
                target_entity_id=TEST_CLIMATE_A,
                target_hvac_mode="cool",
                execution_id="exec_reusable_after_noop",
            )
            assert sat_res["dispatch_status"] == "already_satisfied"
            assert "exec_reusable_after_noop" not in sat_svc._dispatched_executions
            assert len(box_sat["mutation_calls"]) == 0

        # 2. Concurrent dispatch synchronized after preflight allows only 1 POST
        barrier = asyncio.Barrier(2)
        orig_assess = service._climate_service.assess_mode_feasibility

        async def barrier_assess(*args: Any, **kwargs: Any) -> ClimateModePlan:
            res = await orig_assess(*args, **kwargs)
            await barrier.wait()
            return res

        service._climate_service.assess_mode_feasibility = barrier_assess  # type: ignore[method-assign]
        res1, res2 = await asyncio.gather(
            service.dispatch_mode_actuation(
                target_entity_id=TEST_CLIMATE_A,
                target_hvac_mode="cool",
                execution_id="exec_concurrent_direct_001",
            ),
            service.dispatch_mode_actuation(
                target_entity_id=TEST_CLIMATE_A,
                target_hvac_mode="cool",
                execution_id="exec_concurrent_direct_001",
            ),
            return_exceptions=True,
        )
        successes = [r for r in (res1, res2) if isinstance(r, dict) and r.get("dispatched") is True]
        auth_errors = [r for r in (res1, res2) if isinstance(r, AuthorizationError)]
        assert len(successes) == 1
        assert len(auth_errors) == 1
        assert len(state_box["mutation_calls"]) == 1


@pytest.mark.anyio
async def test_internal_http_client_closed_on_all_paths_while_injected_kept_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Internally created httpx.AsyncClient is closed on success, error, timeout, and cancellation;
    injected stays open."""
    close_calls: list[str] = []
    orig_async_client = httpx.AsyncClient

    class TrackingAsyncClient:
        def __init__(self, transport: httpx.MockTransport, tag: str) -> None:
            self._inner = orig_async_client(transport=transport)
            self._tag = tag

        async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
            return await self._inner.post(*args, **kwargs)

        async def aclose(self) -> None:
            close_calls.append(self._tag)
            await self._inner.aclose()

    # Injected client must NOT be closed
    t_ok, _ = make_mock_climate_mode_transport(initial_state="heat")
    injected = TrackingAsyncClient(t_ok, "injected")
    ro_transport, _ = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=ro_transport) as ro_hc:
        svc_injected = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=ro_hc),
            http_client=injected,  # type: ignore[arg-type]
        )
        await svc_injected.dispatch_mode_actuation(TEST_CLIMATE_A, "cool", execution_id="exec_inj_1")
        assert "injected" not in close_calls
        await injected.aclose()

    # Internal clients MUST be closed on success, HTTP error, timeout, and cancellation
    close_calls.clear()
    for scenario in ("success", "http_error", "timeout", "cancel"):
        t_scen, _ = make_mock_climate_mode_transport(
            initial_state="heat",
            post_status=500 if scenario == "http_error" else 200,
            timeout_on_post=(scenario == "timeout"),
        )

        class ScenarioClient(TrackingAsyncClient):
            def __init__(self, *args: Any, _t: httpx.MockTransport = t_scen, _s: str = scenario, **kwargs: Any) -> None:
                super().__init__(_t, _s)

            async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
                if self._tag == "cancel":
                    raise asyncio.CancelledError()
                return await super().post(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", ScenarioClient)
        async with orig_async_client(transport=ro_transport) as ro_hc:
            svc_internal = HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=ro_hc),
                http_client=None,
            )
            if scenario == "success":
                res = await svc_internal.dispatch_mode_actuation(
                    TEST_CLIMATE_A, "cool", execution_id=f"exec_{scenario}"
                )
                assert res["dispatch_status"] == "accepted"
            elif scenario == "http_error":
                with pytest.raises(HomeAssistantConnectionError):
                    await svc_internal.dispatch_mode_actuation(TEST_CLIMATE_A, "cool", execution_id=f"exec_{scenario}")
            elif scenario == "timeout":
                res = await svc_internal.dispatch_mode_actuation(
                    TEST_CLIMATE_A, "cool", execution_id=f"exec_{scenario}"
                )
                assert res["dispatch_status"] == "timeout_uncertain"
            elif scenario == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await svc_internal.dispatch_mode_actuation(TEST_CLIMATE_A, "cool", execution_id=f"exec_{scenario}")

        assert scenario in close_calls


@pytest.mark.anyio
async def test_redirect_response_not_accepted_as_dispatch() -> None:
    """HTTP 3xx redirect from POST /api/services/climate/set_hvac_mode must not be treated as accepted."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat", post_status=302)

    # 302 < 400 in old check; handler returns 302
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "entity_id": TEST_CLIMATE_A,
                    "state": "heat",
                    "attributes": {"hvac_modes": ["heat", "cool", "off"]},
                },
            )
        state_box["mutation_calls"].append({"path": request.url.path})
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:8123/login"})

    redir_transport = httpx.MockTransport(redirect_handler)
    async with httpx.AsyncClient(transport=redir_transport) as http_client:
        svc = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        with pytest.raises(HomeAssistantConnectionError, match="302"):
            await svc.dispatch_mode_actuation(TEST_CLIMATE_A, "cool", execution_id="exec_redir_001")


@pytest.mark.anyio
async def test_verify_mode_state_enforces_single_monotonic_deadline() -> None:
    """verify_mode_state bounds GET and poll sleep to a single deadline and rejects late matching responses."""
    svc = HomeAssistantClimateActuationService()

    async def slow_matching_get_state(entity_id: str) -> dict[str, Any]:
        await asyncio.sleep(0.15)
        return {
            "entity_id": entity_id,
            "state": "cool",
            "attributes": {"hvac_modes": ["heat", "cool", "off"]},
        }

    svc._readonly_client.get_state = slow_matching_get_state  # type: ignore[method-assign]
    res = await svc.verify_mode_state(TEST_CLIMATE_A, "cool", max_timeout=0.05, poll_interval=0.02)
    assert res.passed is False
    assert res.details["reported_hvac_mode"] == "verification_timeout"

    # Non-matching fast response followed by deadline expiry does not exceed deadline
    call_count = 0

    async def mismatch_then_slow(entity_id: str) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {
                "entity_id": entity_id,
                "state": "heat",
                "attributes": {"hvac_modes": ["heat", "cool", "off"]},
            }
        await asyncio.sleep(0.2)
        return {
            "entity_id": entity_id,
            "state": "cool",
            "attributes": {"hvac_modes": ["heat", "cool", "off"]},
        }

    svc._readonly_client.get_state = mismatch_then_slow  # type: ignore[method-assign]
    res2 = await svc.verify_mode_state(TEST_CLIMATE_A, "cool", max_timeout=0.08, poll_interval=0.01)
    assert res2.passed is False


@pytest.mark.anyio
async def test_invalidated_approval_cannot_be_resurrected_by_restoring_allowlist(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invalidated approval stays permanently unusable even if original allowlist config is restored."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        # Mutate allowlist -> invalidates approval permanently
        monkeypatch.setattr(
            settings,
            "HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST",
            json.dumps({TEST_CLIMATE_A: ["heat", "cool", "off", "dry"]}),
        )
        with pytest.raises(AuthorizationError, match="modified after approval"):
            await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})

        rec = ToolExecutionRepository(db_session).get_by_id(ex.id)
        assert rec is not None
        assert rec.status == "failed"
        assert (rec.metadata_json or {}).get("approval_invalidated") is True

        # Restore original allowlist -> invalidated approval MUST NOT resurrect
        monkeypatch.setattr(settings, "HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST", json.dumps(DEFAULT_MODE_ALLOWLIST))
        with pytest.raises((AuthorizationError, ValidationError)):
            await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})
        with pytest.raises((AuthorizationError, ValidationError)):
            engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        assert len(state_box["mutation_calls"]) == 0


def test_verification_failed_persists_finalized_output_on_fresh_lookup(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """verification_failed terminal update persists finalized output_data visible via fresh GET status lookup."""
    transport, state_box = make_mock_climate_mode_transport(
        initial_state="heat",
        mutate_state_on_post=False,
        override_post_verify_state="heat",
    )
    orig_init = HomeAssistantClient.__init__

    def patched_init(self: HomeAssistantClient, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("http_client", httpx.AsyncClient(transport=transport))
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(HomeAssistantClient, "__init__", patched_init)

    async def run_flow() -> str:
        async with httpx.AsyncClient(transport=transport) as http_client:
            act_service = HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=http_client),
                http_client=http_client,
            )
            custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
            monkeypatch.setattr(
                registry,
                "_capabilities",
                {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
            )
            prop = client.post(
                "/api/homeassistant/climate/mode/propose",
                headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
                json={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
            )
            assert prop.status_code == 201
            exec_id = prop.json()["id"]
            engine = ToolExecutionEngine(db_session, registry)
            engine.approve(exec_id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
            failed = await engine.execute(exec_id, caller_permissions={"homeassistant:actuate"})
            assert failed.status == "verification_failed"
            return exec_id

    exec_id = asyncio.run(run_flow())
    db_session.expire_all()
    status_resp = client.get(
        f"/api/homeassistant/climate/mode/execution/{exec_id}",
        headers={"X-Pico-Approval-Token": MOCK_APPROVAL_SECRET},
    )
    assert status_resp.status_code == 200
    body = status_resp.json()
    assert body["status"] == "verification_failed"
    assert body["verification_status"] == "failed"
    assert body["output_data"]["verification_status"] == "failed"
    assert body["output_data"]["reported_hvac_mode"] == "heat"
    assert body["output_data"]["success"] is False
    assert body["output_data"]["verification_details"]["reported_hvac_mode"] == "heat"


@pytest.mark.anyio
async def test_execution_deadline_and_dispatch_timeout_race_boundaries(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers slow preflight, insufficient budget, POST timeout < engine deadline,
    verification after timeout, and cancellation replay."""
    # 1. Slow preflight with no dispatch (never classified as timeout_uncertain)
    t1, box1 = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=t1) as hc1:
        svc1 = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=hc1), http_client=hc1
        )
        orig_assess = svc1._climate_service.assess_mode_feasibility

        async def slow_preflight(*args: Any, **kwargs: Any) -> ClimateModePlan:
            await asyncio.sleep(0.3)
            return await orig_assess(*args, **kwargs)

        svc1._climate_service.assess_mode_feasibility = slow_preflight  # type: ignore[method-assign]
        deadline1 = asyncio.get_running_loop().time() + 0.1
        res1 = await svc1.dispatch_mode_actuation(
            TEST_CLIMATE_A, "cool", execution_id="exec_race_1", execution_deadline=deadline1
        )
        assert res1["dispatched"] is False
        assert res1["dispatch_status"] == "blocked_precondition"
        assert len(box1["mutation_calls"]) == 0

    # 2. Insufficient remaining budget after preflight blocks dispatch
    t2, box2 = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=t2) as hc2:
        svc2 = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=hc2), http_client=hc2
        )
        orig_assess2 = svc2._climate_service.assess_mode_feasibility

        async def budget_eating_preflight(*args: Any, **kwargs: Any) -> ClimateModePlan:
            await asyncio.sleep(0.12)
            return await orig_assess2(*args, **kwargs)

        svc2._climate_service.assess_mode_feasibility = budget_eating_preflight  # type: ignore[method-assign]
        deadline2 = asyncio.get_running_loop().time() + 0.15
        res2 = await svc2.dispatch_mode_actuation(
            TEST_CLIMATE_A, "cool", execution_id="exec_race_2", execution_deadline=deadline2
        )
        assert res2["dispatched"] is False
        assert res2["dispatch_status"] == "blocked_precondition"
        assert len(box2["mutation_calls"]) == 0

    # 3 & 4. POST timeout > engine deadline still fires inner timeout_uncertain & verifies
    monkeypatch.setattr(settings, "HOME_ASSISTANT_ACTUATION_TIMEOUT_SECONDS", 20.0)
    mutation_calls_34: list[dict[str, Any]] = []
    state_34 = {"state": "heat"}

    class SlowPostAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            mutation_calls_34.append({"url": url})
            state_34["state"] = "cool"  # HA actually applied it despite slow response
            await asyncio.sleep(1.0)
            return httpx.Response(200, json=[])

        async def aclose(self) -> None:
            pass

    t_ro34, _ = make_mock_climate_mode_transport(initial_state="cool")
    async with httpx.AsyncClient(transport=t_ro34) as ro34:
        svc34 = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=ro34),
            http_client=SlowPostAsyncClient(),  # type: ignore[arg-type]
        )
        # Override preflight read to see initial "heat", and verify read to see "cool"
        calls_ro = 0

        async def sequenced_get_state(entity_id: str) -> dict[str, Any]:
            nonlocal calls_ro
            calls_ro += 1
            return {
                "entity_id": entity_id,
                "state": "heat" if calls_ro == 1 else "cool",
                "attributes": {"hvac_modes": ["heat", "cool", "off", "fan_only"]},
            }

        svc34._readonly_client.get_state = sequenced_get_state  # type: ignore[method-assign]
        cap34 = HomeAssistantClimateModeActuationCapability(service=svc34)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": cap34},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            ex34 = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex34.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        # Set short engine deadline on persisted record (0.35s) while HA actuation timeout is 20s
        rec34 = ToolExecutionRepository(db_session).get_by_id(ex34.id)
        assert rec34 is not None
        rec34.timeout_seconds = 0.35
        db_session.commit()

        done34 = await engine.execute(ex34.id, caller_permissions={"homeassistant:actuate"})
        assert done34.status == "succeeded"
        assert done34.output_json["dispatch_status"] == "timeout_uncertain"
        assert done34.output_json["verification_status"] == "verified"
        assert len(mutation_calls_34) == 1

    # 5. Cancellation during POST does not allow duplicate dispatch
    cancel_posts: list[str] = []

    class HangingPostClient:
        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            cancel_posts.append(url)
            await asyncio.sleep(5.0)
            return httpx.Response(200, json=[])

    t_ro5, _ = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=t_ro5) as ro5:
        svc5 = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=ro5),
            http_client=HangingPostClient(),  # type: ignore[arg-type]
        )
        task = asyncio.create_task(
            svc5.dispatch_mode_actuation(TEST_CLIMATE_A, "cool", execution_id="exec_cancel_nodup")
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(AuthorizationError, match="already been dispatched"):
            await svc5.dispatch_mode_actuation(TEST_CLIMATE_A, "cool", execution_id="exec_cancel_nodup")
        assert len(cancel_posts) == 1


# =====================================================================
# 9. Transactional Approval Invalidation & Claim-Race Regressions
# =====================================================================


@pytest.mark.anyio
async def test_atomic_successful_invalidation_persists_state_and_ledger_together(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mode allowlist policy rejection atomically transitions queued execution to failed
    and logs authorization_denied."""
    transport, state_box = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=transport) as http_client:
        act_service = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=http_client),
            http_client=http_client,
        )
        custom_cap = HomeAssistantClimateModeActuationCapability(service=act_service)
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )
        engine = ToolExecutionEngine(db_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)

        # Mutate allowlist so target mode is no longer permitted
        monkeypatch.setattr(
            settings,
            "HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST",
            json.dumps({TEST_CLIMATE_A: ["heat", "off"]}),
        )
        with pytest.raises(AuthorizationError, match="no longer permitted"):
            await engine.execute(ex.id, caller_permissions={"homeassistant:actuate"})

        db_session.expire_all()
        rec = ToolExecutionRepository(db_session).get_by_id(ex.id)
        assert rec is not None
        assert rec.status == "failed"
        assert rec.completed_at is not None
        assert rec.error_message is not None
        assert "no longer permitted" in rec.error_message
        assert (rec.metadata_json or {}).get("approval_invalidated") is True
        assert (rec.metadata_json or {}).get("approval_invalidated_at") is not None
        assert (rec.metadata_json or {}).get("approval_invalidation_reason") == rec.error_message

        events = EventLedgerRepository(db_session).list_events(execution_id=ex.id, event_type="authorization_denied")
        assert len(events) == 1
        assert len(state_box["mutation_calls"]) == 0


def test_invalidation_transaction_rolls_back_on_ledger_failure(
    test_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure before commit rolls back both the execution invalidation and the ledger event."""
    SessionLocalTest = sessionmaker(bind=test_engine, autocommit=False, autoflush=False)
    with SessionLocalTest() as session:
        engine = ToolExecutionEngine(session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        approved = engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        assert approved.status == "queued"
        exec_id = approved.id
        digest = approved.input_digest
        app_digest = approved.approval_input_digest

    with SessionLocalTest() as fail_session:
        repo = ToolExecutionRepository(fail_session)

        def fail_flush(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("Simulated ledger flush failure before commit")

        monkeypatch.setattr(fail_session, "flush", fail_flush)
        with pytest.raises(RuntimeError, match="Simulated ledger flush failure"):
            repo.invalidate_queued_approval_atomically(
                execution_id=exec_id,
                expected_digest=digest,
                expected_approval_digest=app_digest,
                reason="Simulated policy rejection",
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                ledger_payload={"reason": "Simulated policy rejection"},
            )

    with SessionLocalTest() as verify_session:
        rec = ToolExecutionRepository(verify_session).get_by_id(exec_id)
        assert rec is not None
        assert rec.status == "queued"
        assert rec.completed_at is None
        assert not (rec.metadata_json or {}).get("approval_invalidated")
        denied = EventLedgerRepository(verify_session).list_events(
            execution_id=exec_id, event_type="authorization_denied"
        )
        assert len(denied) == 0


@pytest.mark.anyio
async def test_claim_versus_invalidation_race_across_separate_sessions(
    test_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent claim_for_execution() vs invalidate_queued_approval_atomically() allows at most one winner."""
    import concurrent.futures
    import threading

    SessionLocalTest = sessionmaker(bind=test_engine, autocommit=False, autoflush=False)
    with SessionLocalTest() as setup_session:
        engine = ToolExecutionEngine(setup_session, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        approved = engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        exec_id = approved.id
        digest = approved.input_digest
        app_digest = approved.approval_input_digest
        input_snap = dict(approved.input_json)

    race_barrier = threading.Barrier(2)

    def run_claim() -> ToolExecution | None:
        with SessionLocalTest() as s1:
            repo1 = ToolExecutionRepository(s1)
            race_barrier.wait(timeout=5.0)
            return repo1.claim_for_execution(
                execution_id=exec_id,
                expected_digest=digest,
                expected_input=input_snap,
                expected_approval_digest=app_digest,
                is_consequential=True,
                metadata_json={"dispatch_consumed": True},
            )

    def run_invalidation() -> ToolExecution | None:
        with SessionLocalTest() as s2:
            repo2 = ToolExecutionRepository(s2)
            race_barrier.wait(timeout=5.0)
            return repo2.invalidate_queued_approval_atomically(
                execution_id=exec_id,
                expected_digest=digest,
                expected_approval_digest=app_digest,
                reason="Concurrent policy invalidation",
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                ledger_payload={"reason": "Concurrent policy invalidation"},
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_claim = pool.submit(run_claim)
        f_inv = pool.submit(run_invalidation)
        claimed_res = f_claim.result(timeout=10.0)
        inv_res = f_inv.result(timeout=10.0)

    # Exactly one conditional transition must win
    assert (claimed_res is not None) ^ (inv_res is not None)

    with SessionLocalTest() as check_session:
        final_rec = ToolExecutionRepository(check_session).get_by_id(exec_id)
        assert final_rec is not None
        if claimed_res is not None:
            assert final_rec.status == "running"
            assert not (final_rec.metadata_json or {}).get("approval_invalidated")
            events = EventLedgerRepository(check_session).list_events(
                execution_id=exec_id, event_type="authorization_denied"
            )
            assert any((e.payload_json or {}).get("approval_invalidated") is False for e in events)
        else:
            assert final_rec.status == "failed"
            assert (final_rec.metadata_json or {}).get("approval_invalidated") is True

    # Even if a claim won before allowlist removal, fresh pre-dispatch mode check still blocks mutation
    monkeypatch.setattr(
        settings,
        "HOME_ASSISTANT_CLIMATE_MODE_ALLOWLIST",
        json.dumps({TEST_CLIMATE_A: ["heat", "off"]}),
    )
    t_block, box_block = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=t_block) as hc_block:
        svc_block = HomeAssistantClimateActuationService(
            readonly_client=HomeAssistantClient(http_client=hc_block),
            http_client=hc_block,
        )
        with pytest.raises(ValidationError, match="not permitted"):
            await svc_block.dispatch_mode_actuation(TEST_CLIMATE_A, "cool", execution_id="exec_post_claim_block")
        assert len(box_block["mutation_calls"]) == 0


def test_claim_winner_cannot_be_overwritten_by_invalidation(test_engine: Engine) -> None:
    """When claim_for_execution wins first, invalidate_queued_approval_atomically cannot overwrite running state."""
    SessionLocalTest = sessionmaker(bind=test_engine, autocommit=False, autoflush=False)
    with SessionLocalTest() as s_setup:
        engine = ToolExecutionEngine(s_setup, registry)
        with trusted_climate_mode_snapshot(
            entity_id=TEST_CLIMATE_A,
            target_hvac_mode="cool",
            current_hvac_mode="heat",
            hvac_modes=["heat", "cool", "off", "fan_only"],
        ):
            ex = engine.submit(
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                caller_permissions={"homeassistant:actuate"},
            )
        approved = engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
        exec_id = approved.id
        digest = approved.input_digest
        app_digest = approved.approval_input_digest
        input_snap = dict(approved.input_json)

    with SessionLocalTest() as s1:
        claimed = ToolExecutionRepository(s1).claim_for_execution(
            execution_id=exec_id,
            expected_digest=digest,
            expected_input=input_snap,
            expected_approval_digest=app_digest,
            is_consequential=True,
            metadata_json={"dispatch_consumed": True},
        )
        assert claimed is not None
        assert claimed.status == "running"

    with SessionLocalTest() as s2:
        inv_res = ToolExecutionRepository(s2).invalidate_queued_approval_atomically(
            execution_id=exec_id,
            expected_digest=digest,
            expected_approval_digest=app_digest,
            reason="Late policy invalidation after claim",
            capability_id="homeassistant.allowlisted_climate_mode_actuate",
            ledger_payload={"reason": "Late policy invalidation after claim"},
        )
        assert inv_res is None

    with SessionLocalTest() as s_check:
        final_rec = ToolExecutionRepository(s_check).get_by_id(exec_id)
        assert final_rec is not None
        assert final_rec.status == "running"
        assert (final_rec.metadata_json or {}).get("dispatch_consumed") is True
        assert not (final_rec.metadata_json or {}).get("approval_invalidated")
        events = EventLedgerRepository(s_check).list_events(execution_id=exec_id, event_type="authorization_denied")
        assert any((e.payload_json or {}).get("approval_invalidated") is False for e in events)


@pytest.mark.anyio
async def test_invalidation_winner_prevents_subsequent_claim_and_dispatch(
    test_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When invalidate_queued_approval_atomically wins first, subsequent claim and execute() are blocked."""
    SessionLocalTest = sessionmaker(bind=test_engine, autocommit=False, autoflush=False)
    t_mock, box_mock = make_mock_climate_mode_transport(initial_state="heat")
    async with httpx.AsyncClient(transport=t_mock) as hc_mock:
        custom_cap = HomeAssistantClimateModeActuationCapability(
            service=HomeAssistantClimateActuationService(
                readonly_client=HomeAssistantClient(http_client=hc_mock),
                http_client=hc_mock,
            )
        )
        monkeypatch.setattr(
            registry,
            "_capabilities",
            {**registry._capabilities, "homeassistant.allowlisted_climate_mode_actuate": custom_cap},
        )

        with SessionLocalTest() as s_setup:
            engine = ToolExecutionEngine(s_setup, registry)
            with trusted_climate_mode_snapshot(
                entity_id=TEST_CLIMATE_A,
                target_hvac_mode="cool",
                current_hvac_mode="heat",
                hvac_modes=["heat", "cool", "off", "fan_only"],
            ):
                ex = engine.submit(
                    capability_id="homeassistant.allowlisted_climate_mode_actuate",
                    input_data={"target_entity_id": TEST_CLIMATE_A, "target_hvac_mode": "cool"},
                    caller_permissions={"homeassistant:actuate"},
                )
            approved = engine.approve(ex.id, approver="operator@pico.local", approval_token=MOCK_APPROVAL_SECRET)
            exec_id = approved.id
            digest = approved.input_digest
            app_digest = approved.approval_input_digest
            input_snap = dict(approved.input_json)

        with SessionLocalTest() as s1:
            inv_res = ToolExecutionRepository(s1).invalidate_queued_approval_atomically(
                execution_id=exec_id,
                expected_digest=digest,
                expected_approval_digest=app_digest,
                reason="Policy invalidation won race",
                capability_id="homeassistant.allowlisted_climate_mode_actuate",
                ledger_payload={"reason": "Policy invalidation won race"},
            )
            assert inv_res is not None
            assert inv_res.status == "failed"
            assert (inv_res.metadata_json or {}).get("approval_invalidated") is True

        with SessionLocalTest() as s2:
            claimed = ToolExecutionRepository(s2).claim_for_execution(
                execution_id=exec_id,
                expected_digest=digest,
                expected_input=input_snap,
                expected_approval_digest=app_digest,
                is_consequential=True,
                metadata_json={"dispatch_consumed": True},
            )
            assert claimed is None

        with SessionLocalTest() as s3:
            with pytest.raises(ValidationError, match="status 'failed'"):
                await ToolExecutionEngine(s3, registry).execute(exec_id, caller_permissions={"homeassistant:actuate"})

        assert len(box_mock["mutation_calls"]) == 0
