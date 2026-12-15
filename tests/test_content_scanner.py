"""Comprehensive tests for P1 Automatic Content Classification & Privacy Scanner.

All credentials, tokens, payment cards, SSNs, IBANs, emails, and phone numbers
in this file are strictly synthetic test values.
"""

from __future__ import annotations

import logging
import re

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from pico.core.classification import CLASSIFICATION_SEVERITY, normalize_classification
from pico.core.config import settings
from pico.core.content_scanner import (
    SCANNER_VERSION,
    BaseRecognizer,
    ContentScanner,
    ScannerFinding,
)
from pico.core.id_gen import generate_id
from pico.models.event_ledger import LedgerEvent
from pico.models.message import Message
from pico.providers.cloud import CloudProvider
from pico.providers.errors import ProviderConfigurationError
from pico.providers.types import ChatMessage
from pico.schemas.context import ContextItem
from pico.schemas.conversation import ConversationCreate
from pico.schemas.message import MessageCreate
from pico.services.context_compiler import ContextCompiler
from pico.services.conversation_service import ConversationService
from pico.services.memory_service import MemoryService
from pico.services.routing_service import RoutingService


def _make_synthetic_luhn_card(prefix: str = "411111111111111") -> str:
    """Compute a synthetic 16-digit Luhn-valid number (15-digit prefix + check digit)."""
    digits = [int(d) for d in prefix]
    total = 0
    for idx, n in enumerate(reversed(digits)):
        if idx % 2 == 0:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    check = (10 - (total % 10)) % 10
    return prefix + str(check)


# ---------------------------------------------------------------------------
# 1 & 2. Synthetic SECRET and SENSITIVE detection on PUBLIC messages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("openai_key", "Here is my key: sk-proj-SyntheticTestKey1234567890abcd"),
        ("github_pat", "token is ghp_SyntheticGitHubToken1234567890abcd"),
        ("aws_key", "aws_access_key_id = AKIA9876543210SYNTH1"),
        ("bearer", "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.sig1234567890"),
        ("private_key", "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA...\n-----END RSA PRIVATE KEY-----"),
        ("db_uri", "postgres://appuser:sUpErSeCrEtPass99@db.internal.local:5432/pico"),
        ("contextual_secret", "client_secret = 'syn_secret_value_9876543210'"),
    ],
)
def test_public_message_with_synthetic_secret_becomes_secret(label: str, payload: str) -> None:
    scanner = ContentScanner()
    res = scanner.scan(payload, caller_classification="PUBLIC")
    assert res.effective_classification == "SECRET", f"Failed for {label}"
    assert res.detected_classification == "SECRET"
    assert res.upgraded is True
    assert res.detection_category == "secret"
    assert res.scanner_version == SCANNER_VERSION
    assert len(res.rule_ids) >= 1


@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("email", "Please reply to jane.synthetic@acme-test.org"),
        ("phone", "Call me at +1-555-234-5678 tomorrow"),
        ("luhn_card", f"Card number is {_make_synthetic_luhn_card()}"),
        ("us_ssn", "My SSN is 123-45-6789 for verification"),
        ("iban", "Transfer to IBAN DE89370400440532013000"),
    ],
)
def test_public_message_with_synthetic_pii_becomes_sensitive(label: str, payload: str) -> None:
    scanner = ContentScanner()
    res = scanner.scan(payload, caller_classification="PUBLIC")
    assert res.effective_classification == "SENSITIVE", f"Failed for {label}"
    assert res.detected_classification == "SENSITIVE"
    assert res.upgraded is True
    assert res.detection_category == "pii"
    assert len(res.rule_ids) >= 1


def test_zero_width_obfuscation_cannot_bypass_secret_detection() -> None:
    scanner = ContentScanner()
    obfuscated = "token: ghp_\u200bSynthetic\u200cGitHubToken1234567890"
    res = scanner.scan(obfuscated, caller_classification="PUBLIC")
    assert res.effective_classification == "SECRET"


# ---------------------------------------------------------------------------
# 3, 4, 5, 6. Monotonicity, mixed context, missing/invalid, clean PUBLIC
# ---------------------------------------------------------------------------


def test_secret_context_mixed_with_public_produces_secret() -> None:
    compiler = ContextCompiler()
    items = [
        ContextItem(
            id="pub_1",
            item_type="conversation_message",
            role="user",
            content="What is the weather in Tokyo?",
            source_provenance="msg:pub_1",
            data_classification="PUBLIC",
            priority=90,
        ),
        ContextItem(
            id="sec_1",
            item_type="memory_fact",
            role="system",
            content="Key: ghp_SyntheticMixedContextToken1234567890",
            source_provenance="mem:sec_1",
            data_classification="PUBLIC",
            priority=40,
        ),
    ]
    compiled = compiler.compile(items)
    assert compiled.effective_classification == "SECRET"


@pytest.mark.parametrize("existing", ["PUBLIC", "INTERNAL", "SENSITIVE", "SECRET"])
@pytest.mark.parametrize("caller", ["PUBLIC", "INTERNAL", "SENSITIVE", "SECRET", None, "INVALID"])
@pytest.mark.parametrize(
    "content",
    [
        "Clean public question about sorting algorithms.",
        "Contact jane.synthetic@acme-test.org for details.",
        "Token is ghp_SyntheticMonotonicityToken123456789",
    ],
)
def test_monotonicity_property_never_downgrades(
    existing: str,
    caller: str | None,
    content: str,
) -> None:
    scanner = ContentScanner()
    res = scanner.scan(content, existing_classification=existing, caller_classification=caller)
    eff_sev = CLASSIFICATION_SEVERITY[res.effective_classification]
    assert eff_sev >= CLASSIFICATION_SEVERITY[existing]
    if caller is not None:
        assert eff_sev >= CLASSIFICATION_SEVERITY[normalize_classification(caller)]
    assert eff_sev >= CLASSIFICATION_SEVERITY[res.detected_classification]


def test_caller_cannot_downgrade_sensitive_or_secret() -> None:
    scanner = ContentScanner()
    res_sens = scanner.scan("harmless text", existing_classification="SENSITIVE", caller_classification="PUBLIC")
    assert res_sens.effective_classification == "SENSITIVE"

    res_sec = scanner.scan("harmless text", existing_classification="SECRET", caller_classification="PUBLIC")
    assert res_sec.effective_classification == "SECRET"


@pytest.mark.parametrize("bad_label", [None, "", "   ", "TOP_SECRET", "UNCLASSIFIED", "publicly"])
def test_missing_and_invalid_classifications_remain_internal(bad_label: str | None) -> None:
    scanner = ContentScanner()
    res = scanner.scan("Clean harmless sentence.", caller_classification=bad_label)
    assert res.effective_classification == "INTERNAL"


def test_clean_public_content_remains_public() -> None:
    scanner = ContentScanner()
    res = scanner.scan("Explain binary search in Python.", caller_classification="PUBLIC")
    assert res.effective_classification == "PUBLIC"
    assert res.detected_classification == "PUBLIC"
    assert res.upgraded is False
    assert res.rule_ids == []


# ---------------------------------------------------------------------------
# 7, 8, 9. Uncertainty, exceptions, and direct CloudProvider defense in depth
# ---------------------------------------------------------------------------


def test_scanner_uncertainty_defaults_to_private() -> None:
    scanner = ContentScanner()
    res = scanner.scan(None, caller_classification="PUBLIC")
    assert res.indeterminate is True
    assert res.effective_classification != "PUBLIC"
    assert res.effective_classification == "INTERNAL"


class _BrokenScanner(ContentScanner):
    def scan(self, content, existing_classification=None, caller_classification=None):  # type: ignore[override]
        raise RuntimeError("Simulated scanner failure with sk-secret-should-not-leak")


@pytest.mark.anyio
async def test_scanner_exception_fails_closed_for_cloud_dispatch() -> None:
    captured_events: list[dict] = []
    called_network = False

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal called_network
        called_network = True
        return httpx.Response(status_code=200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as client:
        provider = CloudProvider(
            api_key="sk-cloud-test-key",
            enabled=True,
            http_client=client,
            content_scanner=_BrokenScanner(),
            security_event_sink=captured_events.append,
        )
        with pytest.raises(ProviderConfigurationError, match="content scanner failed"):
            async for _ in provider.stream_chat(
                [ChatMessage(role="user", content="Clean PUBLIC text", data_classification="PUBLIC")]
            ):
                pass

    assert called_network is False
    assert len(captured_events) == 1
    assert captured_events[0]["event_type"] == "cloud_dispatch_blocked"
    assert "SCANNER_EXCEPTION" in captured_events[0]["rule_ids"]


@pytest.mark.anyio
async def test_unavailable_scanner_fails_closed_for_cloud_dispatch() -> None:
    called_network = False

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal called_network
        called_network = True
        return httpx.Response(status_code=200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as client:
        provider = CloudProvider(
            api_key="sk-cloud-test-key",
            enabled=True,
            http_client=client,
        )
        provider._scanner = None
        with pytest.raises(ProviderConfigurationError, match="unavailable"):
            async for _ in provider.stream_chat(
                [ChatMessage(role="user", content="Clean PUBLIC text", data_classification="PUBLIC")]
            ):
                pass

    assert called_network is False


@pytest.mark.anyio
async def test_direct_cloud_provider_call_blocks_mislabeled_public_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    synthetic_secret = "ghp_SyntheticDirectCloudLeak9876543210"
    captured_events: list[dict] = []
    called_network = False

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal called_network
        called_network = True
        return httpx.Response(status_code=200)

    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as client:
        provider = CloudProvider(
            api_key="sk-cloud-test-key",
            enabled=True,
            http_client=client,
            security_event_sink=captured_events.append,
        )
        with pytest.raises(ProviderConfigurationError, match="SECRET"):
            async for _ in provider.stream_chat(
                [ChatMessage(role="user", content=f"Use {synthetic_secret}", data_classification="PUBLIC")]
            ):
                pass

    assert called_network is False
    assert len(captured_events) == 1
    assert captured_events[0]["effective_classification"] == "SECRET"
    assert synthetic_secret not in str(captured_events)
    assert synthetic_secret not in caplog.text


# ---------------------------------------------------------------------------
# 10, 11, 12. Memory, tool output, persistence, and log/audit redaction
# ---------------------------------------------------------------------------


def test_memory_and_tool_outputs_are_scanned(db_session: Session) -> None:
    mem_service = MemoryService(db_session)
    w_item = mem_service.put_working_state(
        session_id="sess_scan_1",
        key="api_cfg",
        content="sk-proj-SyntheticWorkingMemoryKey1234567890",
        data_classification="PUBLIC",
    )
    assert w_item.data_classification == "SECRET"

    e_item = mem_service.record_event(
        event_type="contact_lookup",
        description="Looked up jane.synthetic@acme-test.org",
        source_provenance="tool:contacts",
        data_classification="PUBLIC",
    )
    assert e_item.data_classification == "SENSITIVE"

    s_item, _ = mem_service.save_fact(
        subject="user",
        predicate="phone",
        content="Primary phone is +1-555-867-5309",
        data_classification="PUBLIC",
    )
    assert s_item.data_classification == "SENSITIVE"

    p_item = mem_service.create_procedure(
        name="deploy",
        description="Deploy with ghp_SyntheticProcToken1234567890abcd",
        steps_json=[{"step": 1}],
        data_classification="PUBLIC",
    )
    assert p_item.data_classification == "SECRET"

    # Tool output in ContextCompiler
    compiler = ContextCompiler()
    compiled = compiler.compile(
        [
            ContextItem(
                id="tool_out_1",
                item_type="tool_output",
                role="tool",
                content="Tool returned SSN 123-45-6789",
                source_provenance="tool:db_read",
                data_classification="PUBLIC",
                priority=50,
            )
        ]
    )
    assert compiled.effective_classification == "SENSITIVE"
    assert compiled.items[0].metadata["content_scan"]["upgraded"] is True


def test_classification_survives_persistence_and_context_reconstruction(db_session: Session) -> None:
    conv_svc = ConversationService(db_session)
    conv = conv_svc.create_conversation(ConversationCreate(title="Persistence Scan Test"))
    synthetic_secret = "ghp_SyntheticPersistenceToken1234567890"

    msg_resp = conv_svc.create_message(
        conv.id,
        MessageCreate(
            role="user",
            content=f"My token is {synthetic_secret}",
            data_classification="PUBLIC",
        ),
    )
    assert msg_resp.data_classification == "SECRET"

    # Reconstruct context in a new ContextCompiler instance
    compiler = ContextCompiler()
    compiled = compiler.compile_conversation_context(
        db=db_session,
        conversation_id=conv.id,
        user_message_id=generate_id("msg"),
        user_content="Follow up clean question",
        user_classification="PUBLIC",
    )
    assert compiled.effective_classification == "SECRET"


def test_chat_stream_upgrades_secret_pins_locally_and_redacts_audit(
    client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "CLOUD_ENABLED", True)
    conv_res = client.post("/api/conversations", json={"title": "Chat Scanner Integration"})
    assert conv_res.status_code == 201
    conv_id = conv_res.json()["id"]

    synthetic_secret = "sk-proj-SyntheticChatStreamKey1234567890abcd"
    caplog.set_level(logging.DEBUG)

    res = client.post(
        "/api/chat/stream",
        json={
            "conversation_id": conv_id,
            "message": f"Plan architecture using {synthetic_secret}",
            "data_classification": "PUBLIC",
            "task_category": "planning",
        },
    )
    assert res.status_code == 200
    assert synthetic_secret not in caplog.text

    # Persisted user message must be SECRET
    msgs = db_session.query(Message).filter(Message.conversation_id == conv_id).all()
    assert any(m.role == "user" and m.data_classification == "SECRET" for m in msgs)

    # Audit ledger event must exist and must NOT contain the raw secret
    ledger_events = (
        db_session.query(LedgerEvent)
        .filter(
            LedgerEvent.correlation_id == conv_id,
            LedgerEvent.event_type == "content_classification_upgraded",
        )
        .all()
    )
    assert len(ledger_events) == 1
    payload_str = str(ledger_events[0].payload_json)
    assert synthetic_secret not in payload_str
    assert ledger_events[0].data_classification == "SECRET"


# ---------------------------------------------------------------------------
# 13 & 14. False-positive resistance & extensibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "safe_text",
    [
        "Set api_key = os.getenv('OPENAI_API_KEY') in your app.",
        "Use Authorization: Bearer <your_token_here> in the header.",
        "Example config: api_key = 'YOUR_API_KEY'",
        "Connection string format: postgres://user:<password>@localhost:5432/app",
        "Release version 2026-12-15 and IPv4 192.168.1.100 are not phone numbers.",
        "Invalid card 4111-1111-1111-1112 fails Luhn checksum.",
        "Dummy SSN 000-00-0000 and 999-12-3456 are not valid.",
        "Send sample output to user@example.com for testing.",
    ],
)
def test_common_safe_placeholders_do_not_false_positive(safe_text: str) -> None:
    scanner = ContentScanner()
    res = scanner.scan(safe_text, caller_classification="PUBLIC")
    assert res.effective_classification == "PUBLIC", f"False positive on: {safe_text} -> {res.rule_ids}"


def test_extensible_custom_recognizer_without_modifying_router() -> None:
    class UkNinoRecognizer(BaseRecognizer):
        rule_id = "PII_UK_NINO"
        category = "pii"
        classification = "SENSITIVE"
        confidence = "high"
        _PAT = re.compile(r"\b[A-CEGHJ-PR-TW-Z]{2}\d{6}[A-D]\b")

        def scan(self, text: str) -> list[ScannerFinding]:
            if self._PAT.search(text):
                return [
                    ScannerFinding(
                        category="pii",
                        rule_id=self.rule_id,
                        detected_classification=self.classification,
                        confidence=self.confidence,
                        reason="Detected UK National Insurance Number pattern.",
                    )
                ]
            return []

    scanner = ContentScanner()
    scanner.register_recognizer(UkNinoRecognizer())
    res = scanner.scan("NINO is AB123456C", caller_classification="PUBLIC")
    assert res.effective_classification == "SENSITIVE"
    assert "PII_UK_NINO" in res.rule_ids

    # RoutingService consumes the effective classification without code changes
    router = RoutingService()
    decision = router.resolve_route(
        task_category="planning",
        data_classification=res.effective_classification,
    )
    assert decision.provider != "cloud"
    assert decision.cloud_approved is False


# ---------------------------------------------------------------------------
# 15. PR #141 Security Hardening Regression Tests
# ---------------------------------------------------------------------------


def _make_synthetic_verhoeff_aadhaar(prefix11: str = "23456789012") -> str:
    """Compute a synthetic 12-digit Verhoeff-valid Aadhaar-shaped number."""
    from pico.core.content_scanner import _VERHOEFF_D, _VERHOEFF_P

    inv = (0, 4, 3, 2, 1, 5, 6, 7, 8, 9)
    c = 0
    for idx, ch in enumerate(reversed(prefix11)):
        c = _VERHOEFF_D[c][_VERHOEFF_P[(idx + 1) % 8][ord(ch) - 48]]
    check = inv[c]
    return prefix11 + str(check)


@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("github_example_substr", "ghp_AbCdEf12example34567890XyZ"),
        ("openai_sample_substr", "sk-proj-sampleToken999999999999abcd"),
        ("bearer_redacted_substr", "Authorization: Bearer syn_redacted_token_1234567890"),
        ("contextual_dummy_substr", "client_secret = 'syn_dummy_secret_value_987654'"),
        ("aws_non_canonical_example", "AKIA987654321EXAMPLE"),
    ],
)
def test_genuine_tokens_containing_placeholder_substrings_become_secret(label: str, payload: str) -> None:
    scanner = ContentScanner()
    res = scanner.scan(payload, caller_classification="PUBLIC")
    assert res.effective_classification == "SECRET", f"Bypassed on {label}: {res.rule_ids}"
    assert res.detected_classification == "SECRET"
    assert res.upgraded is True


def test_long_jwt_across_chunk_boundary_is_secret() -> None:
    scanner = ContentScanner()
    chunk_boundary = scanner.chunk_size
    # Longest supported JWT: header (eyJ + 512), payload (eyJ + 512), signature (512) = 1544 chars
    seg = "A1b2C3d4" * 64
    longest_jwt = f"eyJ{seg}.eyJ{seg}.{seg}"
    assert len(longest_jwt) == 1544

    # Place the JWT squarely across the chunk boundary
    pad_left = "x " * ((chunk_boundary - 700) // 2)
    text = f"{pad_left}{longest_jwt} trailing clean text"
    res = scanner.scan(text, caller_classification="PUBLIC")
    assert res.effective_classification == "SECRET"
    assert "SECRET_JWT_TOKEN" in res.rule_ids


@pytest.mark.parametrize(
    ("kind", "token"),
    [
        ("aws", "AKIA9876543210SYNTH1"),
        ("bearer", "Authorization: Bearer " + ("B1c2D3e4" * 50)),
    ],
)
def test_aws_and_bearer_across_chunk_boundary_are_secret(kind: str, token: str) -> None:
    scanner = ContentScanner()
    boundary = scanner.chunk_size
    pad_left = "a" * (boundary - len(token) // 2 - 1) + " "
    text = f"{pad_left}{token} end"
    res = scanner.scan(text, caller_classification="PUBLIC")
    assert res.effective_classification == "SECRET", f"Missed {kind} across boundary"


def test_aadhaar_verhoeff_validation_and_invalid_checksum_rejection() -> None:
    scanner = ContentScanner()
    valid_digits = _make_synthetic_verhoeff_aadhaar("23456789012")
    grouped = f"{valid_digits[:4]} {valid_digits[4:8]} {valid_digits[8:]}"

    res_grouped = scanner.scan(f"My ID is {grouped}", caller_classification="PUBLIC")
    assert res_grouped.effective_classification == "SENSITIVE"
    assert "PII_IN_AADHAAR" in res_grouped.rule_ids

    res_ctx = scanner.scan(f"Aadhaar: {valid_digits}", caller_classification="PUBLIC")
    assert res_ctx.effective_classification == "SENSITIVE"
    assert "PII_IN_AADHAAR" in res_ctx.rule_ids

    # Flip last digit -> invalid Verhoeff checksum must be rejected
    bad_last = str((int(valid_digits[-1]) + 1) % 10)
    invalid_grouped = f"{valid_digits[:4]} {valid_digits[4:8]} {valid_digits[8:11]}{bad_last}"
    res_invalid = scanner.scan(f"My ID is {invalid_grouped}", caller_classification="PUBLIC")
    assert res_invalid.effective_classification == "PUBLIC"


def test_pan_contextual_recognition_and_non_contextual_exclusion() -> None:
    scanner = ContentScanner()
    res_ctx = scanner.scan("My PAN card is ABCPE1234F for tax filing.", caller_classification="PUBLIC")
    assert res_ctx.effective_classification == "SENSITIVE"
    assert "PII_IN_PAN" in res_ctx.rule_ids

    # Random 10-char code without PAN context should not false-positive
    res_no_ctx = scanner.scan("Build artifact tag ABCPE1234F published.", caller_classification="PUBLIC")
    assert res_no_ctx.effective_classification == "PUBLIC"


def test_indian_mobile_detection_without_arbitrary_ten_digit_false_positives() -> None:
    scanner = ContentScanner()
    res_intl = scanner.scan("Reach me at +91 98765 43210", caller_classification="PUBLIC")
    assert res_intl.effective_classification == "SENSITIVE"
    assert "PII_IN_MOBILE" in res_intl.rule_ids

    res_labelled = scanner.scan("Mobile: 9876543210", caller_classification="PUBLIC")
    assert res_labelled.effective_classification == "SENSITIVE"
    assert "PII_IN_MOBILE" in res_labelled.rule_ids

    # Bare unlabelled 10-digit number must NOT be flagged
    res_bare = scanner.scan("Order reference 9876543210 is ready.", caller_classification="PUBLIC")
    assert res_bare.effective_classification == "PUBLIC"


def test_oversized_content_returns_indeterminate_and_never_public() -> None:
    scanner = ContentScanner(chunk_size=4096, max_input_chars=8192)
    oversized = "clean public word " * 600  # > 8192 chars
    assert len(oversized) > 8192

    res = scanner.scan(oversized, caller_classification="PUBLIC")
    assert res.indeterminate is True
    assert res.effective_classification != "PUBLIC"
    assert res.effective_classification == "SENSITIVE"
    assert "SCANNER_INPUT_SIZE_EXCEEDED" in res.rule_ids


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("label", "content"),
    [
        ("example_substr_token", "ghp_AbCdEf12example34567890XyZ"),
        ("sample_substr_token", "sk-proj-sampleToken999999999999abcd"),
        ("redacted_substr_token", "Authorization: Bearer syn_redacted_token_1234567890"),
        ("in_aadhaar", f"Aadhaar: {_make_synthetic_verhoeff_aadhaar('23456789012')}"),
        ("in_pan", "PAN: ABCPE1234F"),
        ("in_mobile", "Call +91 98765 43210"),
        ("oversized", "clean text " * 100_000),
    ],
    ids=[
        "example_substr_token",
        "sample_substr_token",
        "redacted_substr_token",
        "in_aadhaar",
        "in_pan",
        "in_mobile",
        "oversized-content",
    ],
)
async def test_cloud_provider_blocks_all_hardened_cases_without_leaking_raw_values(
    label: str,
    content: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    captured_events: list[dict] = []
    called_network = False

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal called_network
        called_network = True
        return httpx.Response(status_code=200)

    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as client:
        provider = CloudProvider(
            api_key="sk-cloud-test-key",
            enabled=True,
            http_client=client,
            security_event_sink=captured_events.append,
        )
        with pytest.raises(ProviderConfigurationError):
            async for _ in provider.stream_chat(
                [ChatMessage(role="user", content=content, data_classification="PUBLIC")]
            ):
                pass

    assert called_network is False, f"Network called for {label}"
    assert len(captured_events) == 1
    if label != "oversized":
        assert content not in str(captured_events)
        assert content not in caplog.text


# ---------------------------------------------------------------------------
# 16. Oversized Input Guard Ordering & Constructor Semantics Tests
# ---------------------------------------------------------------------------


def test_oversized_all_whitespace_input_fails_closed_as_indeterminate() -> None:
    scanner = ContentScanner(chunk_size=512, max_input_chars=1024)
    whitespace_payload = "   \n\t " * 300  # 1800 chars > 1024
    assert len(whitespace_payload) > 1024

    res = scanner.scan(whitespace_payload, caller_classification="PUBLIC")
    assert res.indeterminate is True
    assert res.effective_classification == "SENSITIVE"
    assert res.effective_classification != "PUBLIC"
    assert "SCANNER_INPUT_SIZE_EXCEEDED" in res.rule_ids


def test_oversized_input_with_leading_and_trailing_whitespace_fails_closed() -> None:
    scanner = ContentScanner(chunk_size=512, max_input_chars=1024)
    payload = (" " * 600) + "harmless public text" + (" " * 600)
    assert len(payload) > 1024

    res = scanner.scan(payload, caller_classification="PUBLIC")
    assert res.indeterminate is True
    assert res.effective_classification == "SENSITIVE"
    assert res.effective_classification != "PUBLIC"
    assert "SCANNER_INPUT_SIZE_EXCEEDED" in res.rule_ids


def test_oversized_harmless_prefix_with_secret_suffix_is_indeterminate_and_bounded() -> None:
    seen_chunks: list[str] = []

    class _SpyRecognizer(BaseRecognizer):
        rule_id = "TEST_SPY"
        category = "pii"
        classification = "SENSITIVE"
        confidence = "low"

        def scan(self, text: str) -> list[ScannerFinding]:
            seen_chunks.append(text)
            return []

    scanner = ContentScanner(recognizers=[_SpyRecognizer()], chunk_size=512, max_input_chars=1024)
    harmless_prefix = "a" * 1024
    secret_suffix = " ghp_SyntheticSuffixSecret1234567890abcd"
    payload = harmless_prefix + secret_suffix

    res = scanner.scan(payload, caller_classification="PUBLIC")
    assert res.indeterminate is True
    assert res.effective_classification == "SENSITIVE"
    assert res.effective_classification != "PUBLIC"
    assert "SCANNER_INPUT_SIZE_EXCEEDED" in res.rule_ids
    # Confirm only the bounded prefix reached recognizers (never the suffix)
    assert len(seen_chunks) >= 1
    assert all(len(c) <= 1024 for c in seen_chunks)
    assert all("ghp_" not in c for c in seen_chunks)


def test_constructor_respects_max_input_chars_smaller_than_chunk_size() -> None:
    scanner = ContentScanner(chunk_size=8192, max_input_chars=1024)
    assert scanner.max_input_chars == 1024
    assert scanner.chunk_size <= 1024

    with pytest.raises(ValueError, match="max_input_chars"):
        ContentScanner(max_input_chars=0)
    with pytest.raises(ValueError, match="chunk_size"):
        ContentScanner(chunk_size=0)


@pytest.mark.anyio
async def test_cloud_provider_blocks_oversized_whitespace_without_network_call() -> None:
    captured_events: list[dict] = []
    called_network = False

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal called_network
        called_network = True
        return httpx.Response(status_code=200)

    oversized_whitespace = " " * (ContentScanner.DEFAULT_MAX_INPUT_CHARS + 64)
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as client:
        provider = CloudProvider(
            api_key="sk-cloud-test-key",
            enabled=True,
            http_client=client,
            security_event_sink=captured_events.append,
        )
        with pytest.raises(ProviderConfigurationError, match="Cloud dispatch blocked"):
            async for _ in provider.stream_chat(
                [ChatMessage(role="user", content=oversized_whitespace, data_classification="PUBLIC")]
            ):
                pass

    assert called_network is False
    assert len(captured_events) == 1
    assert captured_events[0]["indeterminate"] is True
    assert "SCANNER_INPUT_SIZE_EXCEEDED" in captured_events[0]["rule_ids"]
