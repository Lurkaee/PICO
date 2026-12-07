"""Admission-layer classification resolver for P11.5 Desktop Perception."""

from __future__ import annotations

import re

from pico.perception.classification import CLASSIFICATION_SEVERITY

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN\s+(RSA|EC|OPENSSH|PGP|PRIVATE)\s+KEY-----", re.IGNORECASE),
    re.compile(r"\b(sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
    re.compile(r"\b(api[_-]?key|secret[_-]?key|access[_-]?token|bearer\s+[A-Za-z0-9._-]{12,})\b", re.IGNORECASE),
    re.compile(r"(\.env\b|1password|bitwarden|keepass|credential\s+manager)", re.IGNORECASE),
)

_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(password|passcode|ssn|social\s+security|credit\s+card|cvv|bank|payroll|tax\s+return)\b", re.IGNORECASE),
    re.compile(r"\b(medical|patient|diagnosis|confidential|private|salary|inbox|gmail|outlook)\b", re.IGNORECASE),
)


def resolve_desktop_observation_classification(
    *,
    window_title: str = "",
    extracted_text: str = "",
    requested_classification: str | None = None,
) -> str:
    """Resolve effective classification BEFORE ContextItem admission.

    Invariants:
    1. Screen-derived data has a strict minimum baseline of INTERNAL (never PUBLIC).
    2. Secret/credential indicators elevate to SECRET.
    3. Sensitive indicators or uncertain provenance (missing window title with text)
       conservatively elevate to SENSITIVE.
    4. Requested classification can elevate severity but never downgrade below INTERNAL
       or below detected sensitivity.
    """
    sev = CLASSIFICATION_SEVERITY["INTERNAL"]

    if requested_classification:
        req_upper = requested_classification.strip().upper()
        if req_upper in CLASSIFICATION_SEVERITY:
            sev = max(sev, CLASSIFICATION_SEVERITY[req_upper])
        else:
            # Unknown classification label fails conservatively to SENSITIVE
            sev = max(sev, CLASSIFICATION_SEVERITY["SENSITIVE"])

    combined = f"{window_title}\n{extracted_text}"

    if any(pat.search(combined) for pat in _SECRET_PATTERNS):
        sev = max(sev, CLASSIFICATION_SEVERITY["SECRET"])
    elif any(pat.search(combined) for pat in _SENSITIVE_PATTERNS):
        sev = max(sev, CLASSIFICATION_SEVERITY["SENSITIVE"])
    elif extracted_text.strip() and not window_title.strip():
        # Uncertain provenance without window context elevates conservatively to SENSITIVE
        sev = max(sev, CLASSIFICATION_SEVERITY["SENSITIVE"])

    for label, level in CLASSIFICATION_SEVERITY.items():
        if level == sev:
            return label
    return "SENSITIVE"
