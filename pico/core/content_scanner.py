"""Deterministic, local-only automatic content classification scanner.

Detects SECRET credentials and SENSITIVE PII/financial data using bounded,
ReDoS-safe pattern matching, checksum validation (Luhn, IBAN MOD-97, SSA SSN,
Aadhaar Verhoeff), and conservative placeholder filtering.

Security invariants:
- Monotonic: Effective = MAX(existing_source, caller_declared, scanner_detected).
- Never lowers an established classification.
- Missing/invalid classifications default to INTERNAL.
- Scanner uncertainty, oversized input, or failure never produces PUBLIC
  (defaults to INTERNAL/SENSITIVE and fails closed at the cloud boundary).
- Never stores raw matched secrets or PII in findings, results, or logs.
"""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import Literal

from pydantic import BaseModel, Field

from pico.core.classification import (
    CLASSIFICATION_SEVERITY,
    max_classification,
    normalize_classification,
)

logger = logging.getLogger(__name__)

SCANNER_VERSION = "pico-scanner-v1.1.0"

ConfidenceLevel = Literal["high", "medium", "low", "none"]
DetectionCategory = Literal["secret", "pii", "uncertainty", "error", "none"]

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")

# Exact documentation placeholder literals (never matched as substrings of real tokens)
_EXACT_PLACEHOLDER_LITERALS: frozenset[str] = frozenset(
    {
        "your_api_key",
        "your-api-key",
        "your_token",
        "your-token",
        "your_token_here",
        "your-token-here",
        "your_secret",
        "your-secret",
        "your_password",
        "your-password",
        "your_key_here",
        "your-key-here",
        "insert_token_here",
        "insert_api_key_here",
        "replace_me",
        "changeme",
        "change_me",
        "placeholder",
        "placeholder_token",
        "placeholder_key",
        "example",
        "example_key",
        "example_token",
        "sample",
        "sample_key",
        "sample_token",
        "dummy",
        "dummy_key",
        "dummy_token",
        "redacted",
        "[redacted]",
        "password",
        "secret",
        "token",
        "api_key",
        "access_token_here",
        # Canonical AWS documentation example key ID
        "akiaiosfodnn7example",
    }
)

_CODE_EXPRESSION_PREFIXES: tuple[str, ...] = (
    "os.getenv(",
    "os.environ",
    "process.env.",
    "settings.",
)


def _is_repeated_padding(value: str) -> bool:
    """Return True if token body consists of <= 2 distinct alphanumeric characters."""
    alnum = re.sub(r"[^A-Za-z0-9]", "", value)
    return len(alnum) >= 6 and len(set(alnum.lower())) <= 2


def _is_template_syntax(value: str) -> bool:
    """Return True if value is wrapped in explicit template/placeholder delimiters."""
    return (
        (value.startswith("<") and value.endswith(">"))
        or (value.startswith("${") and value.endswith("}"))
        or (value.startswith("{{") and value.endswith("}}"))
    )


def _is_provider_token_placeholder(value: str) -> bool:
    """Conservative placeholder check for structured provider tokens.

    Never suppresses a credential-shaped token merely because it contains
    substrings like 'example', 'sample', 'dummy', or 'redacted'.
    """
    stripped = value.strip().strip("\"'`")
    if not stripped:
        return True
    if _is_template_syntax(stripped):
        return True
    lower = stripped.lower()
    if lower in _EXACT_PLACEHOLDER_LITERALS:
        return True
    # Strip common provider prefix before checking repeated-char padding (e.g. sk-xxxxxxxx...)
    body = re.sub(
        r"^(?:sk-(?:proj-|svcacct-|admin-|ant-)?|gh[pousr]_|github_pat_|xox[baprs]-|hf_|npm_|pypi-)", "", stripped
    )
    if _is_repeated_padding(body or stripped):
        return True
    return False


def _is_contextual_placeholder(value: str) -> bool:
    """Conservative placeholder check for contextual key=value assignments and URIs."""
    stripped = value.strip().strip("\"'`")
    if not stripped:
        return True
    if _is_template_syntax(stripped):
        return True
    lower = stripped.lower()
    if lower in _EXACT_PLACEHOLDER_LITERALS:
        return True
    if any(lower.startswith(prefix) for prefix in _CODE_EXPRESSION_PREFIXES):
        return True
    if _is_repeated_padding(stripped):
        return True
    return False


def _luhn_valid(digits: str) -> bool:
    """Validate a payment-card digit string using the Luhn algorithm."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    if len(set(digits)) <= 1:
        return False
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _iban_valid(iban: str) -> bool:
    """Validate an IBAN string using ISO 7064 MOD-97-10."""
    cleaned = re.sub(r"\s+", "", iban).upper()
    if not (15 <= len(cleaned) <= 34):
        return False
    if not re.match(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$", cleaned):
        return False
    rearranged = cleaned[4:] + cleaned[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    remainder = 0
    for ch in numeric:
        remainder = (remainder * 10 + (ord(ch) - 48)) % 97
    return remainder == 1


# Verhoeff checksum tables for Indian Aadhaar validation
_VERHOEFF_D: tuple[tuple[int, ...], ...] = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_VERHOEFF_P: tuple[tuple[int, ...], ...] = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def _verhoeff_valid(digits: str) -> bool:
    """Validate a 12-digit Aadhaar number using the Verhoeff checksum algorithm."""
    if not digits.isdigit() or len(digits) != 12:
        return False
    # UIDAI Aadhaar numbers never start with 0 or 1 and are not all identical digits
    if digits[0] in ("0", "1") or len(set(digits)) <= 1:
        return False
    c = 0
    for idx, ch in enumerate(reversed(digits)):
        c = _VERHOEFF_D[c][_VERHOEFF_P[idx % 8][ord(ch) - 48]]
    return c == 0


class ScannerFinding(BaseModel):
    """Structured finding from a single recognizer. Never contains raw secrets or PII."""

    category: DetectionCategory
    rule_id: str
    detected_classification: str
    confidence: ConfidenceLevel
    reason: str


class ContentScanResult(BaseModel):
    """Structured, auditable output of scanning a single content item."""

    original_classification: str
    caller_classification: str | None = None
    detected_classification: str
    effective_classification: str
    detection_category: DetectionCategory
    rule_ids: list[str] = Field(default_factory=list)
    confidence: ConfidenceLevel
    scanner_version: str = SCANNER_VERSION
    upgraded: bool
    reason: str
    findings: list[ScannerFinding] = Field(default_factory=list)
    indeterminate: bool = False
    error: str | None = None


class BaseRecognizer(ABC):
    """Extensible recognizer interface for domain- and country-specific rules."""

    rule_id: str
    category: DetectionCategory
    classification: str
    confidence: ConfidenceLevel
    max_pattern_length: int = 256

    @abstractmethod
    def scan(self, text: str) -> list[ScannerFinding]:
        """Scan normalized text and return zero or more findings (without raw matches)."""


class PrivateKeyRecognizer(BaseRecognizer):
    rule_id = "SECRET_PRIVATE_KEY_BLOCK"
    category: DetectionCategory = "secret"
    classification = "SECRET"
    confidence: ConfidenceLevel = "high"
    max_pattern_length = 128

    _PATTERN = re.compile(
        r"-----BEGIN\s+(?:RSA\s+|EC\s+|DSA\s+|OPENSSH\s+|PGP\s+|ENCRYPTED\s+)?PRIVATE\s+KEY-----",
        re.IGNORECASE,
    )

    def scan(self, text: str) -> list[ScannerFinding]:
        if self._PATTERN.search(text):
            return [
                ScannerFinding(
                    category=self.category,
                    rule_id=self.rule_id,
                    detected_classification=self.classification,
                    confidence=self.confidence,
                    reason="Detected private-key PEM/header block.",
                )
            ]
        return []


class ProviderTokenRecognizer(BaseRecognizer):
    rule_id = "SECRET_PROVIDER_TOKEN"
    category: DetectionCategory = "secret"
    classification = "SECRET"
    confidence: ConfidenceLevel = "high"
    # Longest supported pattern: 3-part JWT (3 + 512 + 1 + 3 + 512 + 1 + 512 = 1544 chars)
    max_pattern_length = 1600

    _RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
        (
            "SECRET_AWS_ACCESS_KEY",
            re.compile(r"\b(?:AKIA|ASIA|AROA|AIDA)[0-9A-Z]{16}\b"),
            "Detected AWS access key identifier pattern.",
        ),
        (
            "SECRET_GITHUB_TOKEN",
            re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,255}\b"),
            "Detected GitHub personal/OAuth access token pattern.",
        ),
        (
            "SECRET_GITHUB_FINE_GRAINED_PAT",
            re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,255}\b"),
            "Detected GitHub fine-grained personal access token pattern.",
        ),
        (
            "SECRET_OPENAI_KEY",
            re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,200}\b"),
            "Detected OpenAI-style secret API key pattern.",
        ),
        (
            "SECRET_ANTHROPIC_KEY",
            re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,200}\b"),
            "Detected Anthropic API key pattern.",
        ),
        (
            "SECRET_STRIPE_KEY",
            re.compile(r"\b(?:sk_live|rk_live)_[0-9A-Za-z]{16,128}\b"),
            "Detected Stripe live secret/restricted key pattern.",
        ),
        (
            "SECRET_SLACK_TOKEN",
            re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,128}\b"),
            "Detected Slack workspace/bot token pattern.",
        ),
        (
            "SECRET_GOOGLE_API_KEY",
            re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
            "Detected Google API key pattern.",
        ),
        (
            "SECRET_HF_TOKEN",
            re.compile(r"\bhf_[A-Za-z0-9]{20,128}\b"),
            "Detected HuggingFace access token pattern.",
        ),
        (
            "SECRET_NPM_TOKEN",
            re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
            "Detected npm access token pattern.",
        ),
        (
            "SECRET_PYPI_TOKEN",
            re.compile(r"\bpypi-[A-Za-z0-9_-]{20,200}\b"),
            "Detected PyPI API token pattern.",
        ),
        (
            "SECRET_JWT_TOKEN",
            re.compile(r"\beyJ[A-Za-z0-9_-]{10,512}\.eyJ[A-Za-z0-9_-]{10,512}\.[A-Za-z0-9_-]{10,512}\b"),
            "Detected signed JSON Web Token (JWT) pattern.",
        ),
    )

    def scan(self, text: str) -> list[ScannerFinding]:
        findings: list[ScannerFinding] = []
        for rule_id, pattern, reason in self._RULES:
            for match in pattern.finditer(text):
                if not _is_provider_token_placeholder(match.group(0)):
                    findings.append(
                        ScannerFinding(
                            category=self.category,
                            rule_id=rule_id,
                            detected_classification=self.classification,
                            confidence=self.confidence,
                            reason=reason,
                        )
                    )
                    break
        return findings


class BearerTokenRecognizer(BaseRecognizer):
    rule_id = "SECRET_BEARER_CREDENTIAL"
    category: DetectionCategory = "secret"
    classification = "SECRET"
    confidence: ConfidenceLevel = "high"
    max_pattern_length = 1600

    _PATTERN = re.compile(
        r"\b(?:Authorization\s*:\s*)?Bearer\s+([A-Za-z0-9._~+/=-]{16,1600})\b",
        re.IGNORECASE,
    )

    def scan(self, text: str) -> list[ScannerFinding]:
        for match in self._PATTERN.finditer(text):
            token = match.group(1)
            if not _is_provider_token_placeholder(token):
                return [
                    ScannerFinding(
                        category=self.category,
                        rule_id=self.rule_id,
                        detected_classification=self.classification,
                        confidence=self.confidence,
                        reason="Detected Authorization Bearer credential.",
                    )
                ]
        return []


class ConnectionStringRecognizer(BaseRecognizer):
    rule_id = "SECRET_DATABASE_CONNECTION_STRING"
    category: DetectionCategory = "secret"
    classification = "SECRET"
    confidence: ConfidenceLevel = "high"
    max_pattern_length = 512

    _PATTERN = re.compile(
        r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss|amqp|mssql)://"
        r"([^:\s/@]{1,64}):([^@\s]{4,128})@([^\s/]{1,255})",
        re.IGNORECASE,
    )

    def scan(self, text: str) -> list[ScannerFinding]:
        for match in self._PATTERN.finditer(text):
            password = match.group(2)
            if not _is_contextual_placeholder(password):
                return [
                    ScannerFinding(
                        category=self.category,
                        rule_id=self.rule_id,
                        detected_classification=self.classification,
                        confidence=self.confidence,
                        reason="Detected database/broker connection string with embedded credentials.",
                    )
                ]
        return []


class ContextualSecretRecognizer(BaseRecognizer):
    rule_id = "SECRET_CONTEXTUAL_ASSIGNMENT"
    category: DetectionCategory = "secret"
    classification = "SECRET"
    confidence: ConfidenceLevel = "medium"
    max_pattern_length = 320

    _PATTERN = re.compile(
        r"\b(?:api[_-]?key|apikey|secret[_-]?key|access[_-]?token|auth[_-]?token|"
        r"private[_-]?key|client[_-]?secret|db[_-]?password|database[_-]?password|"
        r"aws[_-]?secret[_-]?(?:access[_-]?)?key)\s*[:=]\s*[\"']?([A-Za-z0-9._~+/=-]{12,256})[\"']?",
        re.IGNORECASE,
    )

    def scan(self, text: str) -> list[ScannerFinding]:
        for match in self._PATTERN.finditer(text):
            candidate = match.group(1)
            if not _is_contextual_placeholder(candidate):
                return [
                    ScannerFinding(
                        category=self.category,
                        rule_id=self.rule_id,
                        detected_classification=self.classification,
                        confidence=self.confidence,
                        reason="Detected contextual credential assignment with non-placeholder value.",
                    )
                ]
        return []


class CreditCardRecognizer(BaseRecognizer):
    rule_id = "PII_PAYMENT_CARD_LUHN"
    category: DetectionCategory = "pii"
    classification = "SENSITIVE"
    confidence: ConfidenceLevel = "high"
    max_pattern_length = 48

    _PATTERN = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")

    def scan(self, text: str) -> list[ScannerFinding]:
        for match in self._PATTERN.finditer(text):
            digits = re.sub(r"[ -]", "", match.group(0))
            if _luhn_valid(digits):
                return [
                    ScannerFinding(
                        category=self.category,
                        rule_id=self.rule_id,
                        detected_classification=self.classification,
                        confidence=self.confidence,
                        reason="Detected Luhn-validated payment-card number.",
                    )
                ]
        return []


class GovernmentIdRecognizer(BaseRecognizer):
    rule_id = "PII_GOVERNMENT_ID"
    category: DetectionCategory = "pii"
    classification = "SENSITIVE"
    confidence: ConfidenceLevel = "high"
    max_pattern_length = 128

    # Standard US SSN format respecting SSA area/group/serial exclusions
    _SSN_DASHED_RE = re.compile(r"\b(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
    _SSN_CONTEXT_RE = re.compile(
        r"\b(?:ssn|social\s+security(?:\s+number)?)\s*[:=#]?\s*(?!000|666|9\d{2})\d{3}[-]?(?!00)\d{2}[-]?(?!0000)\d{4}\b",
        re.IGNORECASE,
    )
    _IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")

    def scan(self, text: str) -> list[ScannerFinding]:
        findings: list[ScannerFinding] = []
        if self._SSN_DASHED_RE.search(text) or self._SSN_CONTEXT_RE.search(text):
            findings.append(
                ScannerFinding(
                    category=self.category,
                    rule_id="PII_US_SSN",
                    detected_classification=self.classification,
                    confidence=self.confidence,
                    reason="Detected US Social Security Number pattern.",
                )
            )
        for match in self._IBAN_RE.finditer(text):
            if _iban_valid(match.group(0)):
                findings.append(
                    ScannerFinding(
                        category=self.category,
                        rule_id="PII_IBAN",
                        detected_classification=self.classification,
                        confidence=self.confidence,
                        reason="Detected MOD-97 validated IBAN financial account identifier.",
                    )
                )
                break
        return findings


class IndiaPiiRecognizer(BaseRecognizer):
    """Regional PII recognizer for India: Verhoeff-validated Aadhaar, contextual PAN, and +91/labelled mobiles."""

    rule_id = "PII_IN_REGIONAL"
    category: DetectionCategory = "pii"
    classification = "SENSITIVE"
    confidence: ConfidenceLevel = "high"
    max_pattern_length = 128

    # Spaced/dashed 12-digit Aadhaar (must start with 2-9)
    _AADHAAR_GROUPED_RE = re.compile(r"(?<!\d)([2-9]\d{3}[ -]\d{4}[ -]\d{4})(?!\d)")
    # Unspaced 12-digit Aadhaar only when preceded by Aadhaar context
    _AADHAAR_CONTEXT_RE = re.compile(
        r"\b(?:aadhaar|aadhar|uidai)\b[^0-9\n]{0,24}([2-9]\d{11})\b",
        re.IGNORECASE,
    )
    # Indian PAN: 5 letters (4th is entity type), 4 digits, 1 letter, requiring PAN/tax context
    _PAN_CONTEXT_RE = re.compile(
        r"\b(?:pan(?:\s+(?:card|no|number))?|permanent\s+account\s+number|income\s+tax\s+id)\b"
        r"[^\n]{0,32}?\b([A-Z]{3}[ABCFGHLJPTF][A-Z]\d{4}[A-Z])\b",
        re.IGNORECASE,
    )
    # +91 / 0091 Indian mobile (starts with 6-9, optional spaces/hyphens)
    _IN_MOBILE_INTL_RE = re.compile(r"(?<![A-Za-z0-9.])(?:\+91|0091)[-.\s]?([6-9]\d{4}[-.\s]?\d{5})(?!\d)")
    # Labelled 10-digit Indian mobile (never matches unlabelled bare 10-digit numbers)
    _IN_MOBILE_CONTEXT_RE = re.compile(
        r"\b(?:mobile|mob|phone|ph|tel|contact|whatsapp|call)\b[^0-9\n]{0,16}([6-9]\d{4}[-.\s]?\d{5})(?!\d)",
        re.IGNORECASE,
    )

    def scan(self, text: str) -> list[ScannerFinding]:
        findings: list[ScannerFinding] = []

        aadhaar_found = False
        for pattern in (self._AADHAAR_GROUPED_RE, self._AADHAAR_CONTEXT_RE):
            for match in pattern.finditer(text):
                digits = re.sub(r"[ -]", "", match.group(1))
                if _verhoeff_valid(digits):
                    findings.append(
                        ScannerFinding(
                            category="pii",
                            rule_id="PII_IN_AADHAAR",
                            detected_classification="SENSITIVE",
                            confidence="high",
                            reason="Detected Verhoeff-validated Indian Aadhaar identifier.",
                        )
                    )
                    aadhaar_found = True
                    break
            if aadhaar_found:
                break

        pan_match = self._PAN_CONTEXT_RE.search(text)
        if pan_match:
            # Ensure PAN token itself uses uppercase letters (case-sensitive check on group 1)
            pan_token = pan_match.group(1)
            if re.match(r"^[A-Z]{3}[ABCFGHLJPTF][A-Z]\d{4}[A-Z]$", pan_token):
                findings.append(
                    ScannerFinding(
                        category="pii",
                        rule_id="PII_IN_PAN",
                        detected_classification="SENSITIVE",
                        confidence="high",
                        reason="Detected contextual Indian PAN identifier.",
                    )
                )

        for pattern in (self._IN_MOBILE_INTL_RE, self._IN_MOBILE_CONTEXT_RE):
            m = pattern.search(text)
            if m:
                digits = re.sub(r"\D", "", m.group(1))
                if len(digits) == 10 and len(set(digits)) > 2:
                    findings.append(
                        ScannerFinding(
                            category="pii",
                            rule_id="PII_IN_MOBILE",
                            detected_classification="SENSITIVE",
                            confidence="medium",
                            reason="Detected Indian mobile telephone number.",
                        )
                    )
                    break

        return findings


class EmailRecognizer(BaseRecognizer):
    rule_id = "PII_EMAIL_ADDRESS"
    category: DetectionCategory = "pii"
    classification = "SENSITIVE"
    confidence: ConfidenceLevel = "medium"
    max_pattern_length = 256

    _PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,128}\.[A-Za-z]{2,12}\b")
    _PLACEHOLDER_EMAILS = frozenset({"email@example.com", "user@example.com", "your@email.com", "you@example.com"})

    def scan(self, text: str) -> list[ScannerFinding]:
        for match in self._PATTERN.finditer(text):
            candidate = match.group(0).lower()
            if candidate not in self._PLACEHOLDER_EMAILS and not candidate.endswith(".invalid"):
                return [
                    ScannerFinding(
                        category=self.category,
                        rule_id=self.rule_id,
                        detected_classification=self.classification,
                        confidence=self.confidence,
                        reason="Detected email address (personal identifier).",
                    )
                ]
        return []


class PhoneNumberRecognizer(BaseRecognizer):
    rule_id = "PII_PHONE_NUMBER"
    category: DetectionCategory = "pii"
    classification = "SENSITIVE"
    confidence: ConfidenceLevel = "medium"
    max_pattern_length = 32

    # Formatted phone numbers (e.g., +1-555-234-5678, (555) 234-5678, +44 20 7946 0958)
    _FORMATTED_PHONE_RE = re.compile(
        r"(?<![A-Za-z0-9.])(?:\+\d{1,3}[-.\s])?(?:\(\d{2,4}\)[-.\s]?|\d{3}[-.\s])\d{3,4}[-.\s]\d{4}(?![A-Za-z0-9.])"
    )
    _INTL_E164_RE = re.compile(r"(?<![A-Za-z0-9.])\+[1-9]\d{9,14}(?![A-Za-z0-9.])")

    def scan(self, text: str) -> list[ScannerFinding]:
        for pattern in (self._FORMATTED_PHONE_RE, self._INTL_E164_RE):
            for match in pattern.finditer(text):
                digits = re.sub(r"\D", "", match.group(0))
                if 10 <= len(digits) <= 15 and len(set(digits)) > 2:
                    return [
                        ScannerFinding(
                            category=self.category,
                            rule_id=self.rule_id,
                            detected_classification=self.classification,
                            confidence=self.confidence,
                            reason="Detected formatted telephone number.",
                        )
                    ]
        return []


class ContentScanner:
    """Deterministic, local-only content classification scanner."""

    DEFAULT_CHUNK_SIZE = 65_536
    DEFAULT_MIN_OVERLAP = 2_048
    DEFAULT_MAX_INPUT_CHARS = 1_048_576  # 1 MiB character ceiling

    def __init__(
        self,
        recognizers: list[BaseRecognizer] | None = None,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_input_chars: int = DEFAULT_MAX_INPUT_CHARS,
    ) -> None:
        if recognizers is not None:
            self._recognizers: list[BaseRecognizer] = list(recognizers)
        else:
            self._recognizers = [
                PrivateKeyRecognizer(),
                ProviderTokenRecognizer(),
                BearerTokenRecognizer(),
                ConnectionStringRecognizer(),
                ContextualSecretRecognizer(),
                CreditCardRecognizer(),
                GovernmentIdRecognizer(),
                IndiaPiiRecognizer(),
                EmailRecognizer(),
                PhoneNumberRecognizer(),
            ]
        if chunk_size <= 0:
            raise ValueError("chunk_size must be greater than zero.")
        if max_input_chars <= 0:
            raise ValueError("max_input_chars must be greater than zero.")
        self.max_input_chars = max_input_chars
        min_chunk = 4_096 if max_input_chars >= 4_096 else 1
        self.chunk_size = min(max(min_chunk, chunk_size), self.max_input_chars)

    @property
    def chunk_overlap(self) -> int:
        """Overlap derived from the longest registered recognizer pattern (at least 2048 chars)."""
        max_pat = max((getattr(r, "max_pattern_length", 256) for r in self._recognizers), default=256)
        required = max(self.DEFAULT_MIN_OVERLAP, max_pat + 128)
        return min(required, self.chunk_size // 2)

    def register_recognizer(self, recognizer: BaseRecognizer) -> None:
        """Register an additional domain- or country-specific recognizer."""
        self._recognizers.append(recognizer)

    def _normalize_text(self, text: str) -> str:
        """Strip zero-width characters to prevent trivial token-splitting evasion."""
        return _ZERO_WIDTH_RE.sub("", text)

    def _iter_chunks(self, text: str) -> Iterator[str]:
        """Yield bounded overlapping chunks lazily without duplicating the whole input."""
        if len(text) <= self.chunk_size:
            yield text
            return
        step = max(1, self.chunk_size - self.chunk_overlap)
        start = 0
        text_len = len(text)
        while start < text_len:
            yield text[start : start + self.chunk_size]
            if start + self.chunk_size >= text_len:
                break
            start += step

    def scan(
        self,
        content: str | None,
        existing_classification: str | None = None,
        caller_classification: str | None = None,
    ) -> ContentScanResult:
        """Scan content and compute monotonic effective classification.

        Effective = MAX(existing_classification, caller_classification, detected_classification).
        Fails closed (never returns PUBLIC) on missing content, oversized/incomplete input,
        uncertainty, or recognizer errors.
        """
        norm_existing = (
            normalize_classification(existing_classification)
            if existing_classification is not None
            else (normalize_classification(caller_classification) if caller_classification is not None else "INTERNAL")
        )
        norm_caller = normalize_classification(caller_classification) if caller_classification is not None else None
        provided = [c for c in (existing_classification, caller_classification) if c is not None]
        baseline = max_classification(*provided) if provided else "INTERNAL"

        # Fail closed on non-string or None content
        if content is None or not isinstance(content, str):
            effective = max_classification(baseline, "INTERNAL")
            return ContentScanResult(
                original_classification=norm_existing,
                caller_classification=norm_caller,
                detected_classification="INTERNAL",
                effective_classification=effective,
                detection_category="uncertainty",
                rule_ids=["SCANNER_INDETERMINATE_INPUT"],
                confidence="none",
                upgraded=CLASSIFICATION_SEVERITY[effective] > CLASSIFICATION_SEVERITY[baseline],
                reason="Content was missing or non-text; defaulted conservatively to INTERNAL.",
                indeterminate=True,
            )

        try:
            oversized = len(content) > self.max_input_chars
            bounded_raw = content[: self.max_input_chars] if oversized else content

            if not bounded_raw.strip():
                if oversized:
                    size_finding = ScannerFinding(
                        category="uncertainty",
                        rule_id="SCANNER_INPUT_SIZE_EXCEEDED",
                        detected_classification="SENSITIVE",
                        confidence="none",
                        reason=(
                            f"Input exceeded maximum scanner bound ({self.max_input_chars} chars); "
                            "marked indeterminate."
                        ),
                    )
                    effective = max_classification(baseline, "SENSITIVE")
                    return ContentScanResult(
                        original_classification=norm_existing,
                        caller_classification=norm_caller,
                        detected_classification="SENSITIVE",
                        effective_classification=effective,
                        detection_category="uncertainty",
                        rule_ids=["SCANNER_INPUT_SIZE_EXCEEDED"],
                        confidence="none",
                        upgraded=CLASSIFICATION_SEVERITY[effective] > CLASSIFICATION_SEVERITY[baseline],
                        reason=(
                            f"Input exceeded {self.max_input_chars} char scan ceiling; "
                            f"failed closed as indeterminate ({effective})."
                        ),
                        findings=[size_finding],
                        indeterminate=True,
                    )
                return ContentScanResult(
                    original_classification=norm_existing,
                    caller_classification=norm_caller,
                    detected_classification="PUBLIC",
                    effective_classification=baseline,
                    detection_category="none",
                    rule_ids=[],
                    confidence="high",
                    upgraded=False,
                    reason="Empty/whitespace content; preserved baseline classification.",
                )

            normalized = self._normalize_text(bounded_raw)

            findings: list[ScannerFinding] = []
            seen_rules: set[str] = set()

            for chunk in self._iter_chunks(normalized):
                for recognizer in self._recognizers:
                    for finding in recognizer.scan(chunk):
                        if finding.rule_id not in seen_rules:
                            seen_rules.add(finding.rule_id)
                            findings.append(finding)

            if oversized:
                findings.append(
                    ScannerFinding(
                        category="uncertainty",
                        rule_id="SCANNER_INPUT_SIZE_EXCEEDED",
                        detected_classification="SENSITIVE",
                        confidence="none",
                        reason=(
                            f"Input exceeded maximum scanner bound ({self.max_input_chars} chars); "
                            "marked indeterminate."
                        ),
                    )
                )
                detected = max_classification(*(f.detected_classification for f in findings))
                effective = max_classification(baseline, detected)
                rule_ids = [f.rule_id for f in findings]
                return ContentScanResult(
                    original_classification=norm_existing,
                    caller_classification=norm_caller,
                    detected_classification=detected,
                    effective_classification=effective,
                    detection_category="uncertainty" if detected != "SECRET" else "secret",
                    rule_ids=rule_ids,
                    confidence="none" if detected != "SECRET" else "high",
                    upgraded=CLASSIFICATION_SEVERITY[effective] > CLASSIFICATION_SEVERITY[baseline],
                    reason=(
                        f"Input exceeded {self.max_input_chars} char scan ceiling; "
                        f"failed closed as indeterminate ({effective})."
                    ),
                    findings=findings,
                    indeterminate=True,
                )

            if not findings:
                return ContentScanResult(
                    original_classification=norm_existing,
                    caller_classification=norm_caller,
                    detected_classification="PUBLIC",
                    effective_classification=baseline,
                    detection_category="none",
                    rule_ids=[],
                    confidence="high",
                    upgraded=False,
                    reason="No secrets or personal information detected.",
                )

            detected = max_classification(*(f.detected_classification for f in findings))
            effective = max_classification(baseline, detected)
            upgraded = CLASSIFICATION_SEVERITY[effective] > CLASSIFICATION_SEVERITY[baseline]

            dominant_findings = [f for f in findings if f.detected_classification == detected]
            top_category: DetectionCategory = dominant_findings[0].category
            conf_order = {"high": 3, "medium": 2, "low": 1, "none": 0}
            top_confidence = max(dominant_findings, key=lambda f: conf_order[f.confidence]).confidence
            rule_ids = [f.rule_id for f in findings]

            return ContentScanResult(
                original_classification=norm_existing,
                caller_classification=norm_caller,
                detected_classification=detected,
                effective_classification=effective,
                detection_category=top_category,
                rule_ids=rule_ids,
                confidence=top_confidence,
                upgraded=upgraded,
                reason=f"Detected {', '.join(rule_ids)}; effective classification set to {effective}.",
                findings=findings,
            )

        except Exception as exc:
            err_name = type(exc).__name__
            logger.warning("ContentScanner failed with %s; failing closed to SENSITIVE.", err_name)
            effective = max_classification(baseline, "SENSITIVE")
            return ContentScanResult(
                original_classification=norm_existing,
                caller_classification=norm_caller,
                detected_classification="SENSITIVE",
                effective_classification=effective,
                detection_category="error",
                rule_ids=["SCANNER_EXECUTION_ERROR"],
                confidence="none",
                upgraded=CLASSIFICATION_SEVERITY[effective] > CLASSIFICATION_SEVERITY[baseline],
                reason=f"Scanner execution error ({err_name}); failed closed to {effective}.",
                indeterminate=True,
                error=err_name,
            )


_default_scanner = ContentScanner()


def get_content_scanner() -> ContentScanner:
    """Return the process-wide deterministic ContentScanner instance."""
    return _default_scanner
