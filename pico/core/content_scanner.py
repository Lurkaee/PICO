"""Deterministic, local-only automatic content classification scanner.

Detects SECRET credentials and SENSITIVE PII/financial data using bounded,
ReDoS-safe pattern matching, checksum validation (Luhn, IBAN MOD-97, SSA SSN),
and placeholder filtering.

Security invariants:
- Monotonic: Effective = MAX(existing_source, caller_declared, scanner_detected).
- Never lowers an established classification.
- Missing/invalid classifications default to INTERNAL.
- Scanner uncertainty or failure never produces PUBLIC (defaults to INTERNAL/SENSITIVE
  and fails closed at the cloud boundary).
- Never stores raw matched secrets or PII in findings, results, or logs.
"""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from typing import Literal

from pydantic import BaseModel, Field

from pico.core.classification import (
    CLASSIFICATION_SEVERITY,
    max_classification,
    normalize_classification,
)

logger = logging.getLogger(__name__)

SCANNER_VERSION = "pico-scanner-v1.0.0"

ConfidenceLevel = Literal["high", "medium", "low", "none"]
DetectionCategory = Literal["secret", "pii", "uncertainty", "error", "none"]

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")

# Common documentation / code-example placeholders that must not trigger false positives
_PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "your_",
    "your-",
    "<your",
    "placeholder",
    "example",
    "changeme",
    "change_me",
    "replace_me",
    "insert_",
    "dummy",
    "sample",
    "redacted",
    "[redacted]",
    "os.getenv",
    "os.environ",
    "process.env",
    "settings.",
)


def _is_placeholder_value(value: str) -> bool:
    """Return True if a candidate token looks like a safe documentation placeholder."""
    stripped = value.strip().strip("\"'`")
    if not stripped:
        return True
    lower = stripped.lower()
    if stripped.startswith("<") and stripped.endswith(">"):
        return True
    if stripped.startswith("${") and stripped.endswith("}"):
        return True
    if stripped.startswith("{{") and stripped.endswith("}}"):
        return True
    if any(marker in lower for marker in _PLACEHOLDER_MARKERS):
        return True
    # Repeated single character (e.g. "xxxxxxxxxxxx", "000000000000", "************")
    alnum = re.sub(r"[^A-Za-z0-9]", "", stripped)
    if len(alnum) >= 6 and len(set(alnum.lower())) <= 2:
        return True
    return False


def _luhn_valid(digits: str) -> bool:
    """Validate a payment-card digit string using the Luhn algorithm."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    # Reject all-identical digits (e.g. 0000000000000000)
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

    @abstractmethod
    def scan(self, text: str) -> list[ScannerFinding]:
        """Scan normalized text and return zero or more findings (without raw matches)."""


class PrivateKeyRecognizer(BaseRecognizer):
    rule_id = "SECRET_PRIVATE_KEY_BLOCK"
    category: DetectionCategory = "secret"
    classification = "SECRET"
    confidence: ConfidenceLevel = "high"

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
            match = pattern.search(text)
            if match and not _is_placeholder_value(match.group(0)):
                findings.append(
                    ScannerFinding(
                        category=self.category,
                        rule_id=rule_id,
                        detected_classification=self.classification,
                        confidence=self.confidence,
                        reason=reason,
                    )
                )
        return findings


class BearerTokenRecognizer(BaseRecognizer):
    rule_id = "SECRET_BEARER_CREDENTIAL"
    category: DetectionCategory = "secret"
    classification = "SECRET"
    confidence: ConfidenceLevel = "high"

    _PATTERN = re.compile(
        r"\b(?:Authorization\s*:\s*)?Bearer\s+([A-Za-z0-9._~+/=-]{16,512})\b",
        re.IGNORECASE,
    )

    def scan(self, text: str) -> list[ScannerFinding]:
        for match in self._PATTERN.finditer(text):
            token = match.group(1)
            if not _is_placeholder_value(token):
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

    _PATTERN = re.compile(
        r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss|amqp|mssql)://"
        r"([^:\s/@]{1,64}):([^@\s]{4,128})@([^\s/]{1,255})",
        re.IGNORECASE,
    )

    def scan(self, text: str) -> list[ScannerFinding]:
        for match in self._PATTERN.finditer(text):
            password = match.group(2)
            if not _is_placeholder_value(password):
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

    _PATTERN = re.compile(
        r"\b(?:api[_-]?key|apikey|secret[_-]?key|access[_-]?token|auth[_-]?token|"
        r"private[_-]?key|client[_-]?secret|db[_-]?password|database[_-]?password|"
        r"aws[_-]?secret[_-]?(?:access[_-]?)?key)\s*[:=]\s*[\"']?([A-Za-z0-9._~+/=-]{12,256})[\"']?",
        re.IGNORECASE,
    )

    def scan(self, text: str) -> list[ScannerFinding]:
        for match in self._PATTERN.finditer(text):
            candidate = match.group(1)
            if not _is_placeholder_value(candidate):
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

    # Matches 13-19 digit numbers optionally separated by single spaces or hyphens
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


class EmailRecognizer(BaseRecognizer):
    rule_id = "PII_EMAIL_ADDRESS"
    category: DetectionCategory = "pii"
    classification = "SENSITIVE"
    confidence: ConfidenceLevel = "medium"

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

    _CHUNK_SIZE = 65_536
    _CHUNK_OVERLAP = 512

    def __init__(self, recognizers: list[BaseRecognizer] | None = None) -> None:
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
                EmailRecognizer(),
                PhoneNumberRecognizer(),
            ]

    def register_recognizer(self, recognizer: BaseRecognizer) -> None:
        """Register an additional domain- or country-specific recognizer."""
        self._recognizers.append(recognizer)

    def _normalize_text(self, text: str) -> str:
        """Strip zero-width characters to prevent trivial token-splitting evasion."""
        return _ZERO_WIDTH_RE.sub("", text)

    def _iter_chunks(self, text: str) -> list[str]:
        """Split large inputs into bounded overlapping chunks to guarantee linear runtime."""
        if len(text) <= self._CHUNK_SIZE:
            return [text]
        chunks: list[str] = []
        step = self._CHUNK_SIZE - self._CHUNK_OVERLAP
        start = 0
        while start < len(text):
            chunks.append(text[start : start + self._CHUNK_SIZE])
            start += step
        return chunks

    def scan(
        self,
        content: str | None,
        existing_classification: str | None = None,
        caller_classification: str | None = None,
    ) -> ContentScanResult:
        """Scan content and compute monotonic effective classification.

        Effective = MAX(existing_classification, caller_classification, detected_classification).
        Fails closed (never returns PUBLIC) on missing content, uncertainty, or recognizer errors.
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

        if not content.strip():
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

        try:
            normalized = self._normalize_text(content)
            chunks = self._iter_chunks(normalized)
            findings: list[ScannerFinding] = []
            seen_rules: set[str] = set()

            for chunk in chunks:
                for recognizer in self._recognizers:
                    for finding in recognizer.scan(chunk):
                        if finding.rule_id not in seen_rules:
                            seen_rules.add(finding.rule_id)
                            findings.append(finding)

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

            # Pick dominant category and highest confidence among findings at detected level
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
            # Fail closed: never allow PUBLIC on scanner error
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
