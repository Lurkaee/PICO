"""Canonical data classification constants and monotonic severity helpers.

Severity order: PUBLIC (0) < INTERNAL (1) < SENSITIVE (2) < SECRET (3).
Missing, empty, or invalid classifications always fail closed to INTERNAL.
"""

from __future__ import annotations

from collections.abc import Iterable

VALID_CLASSIFICATIONS: frozenset[str] = frozenset({"PUBLIC", "INTERNAL", "SENSITIVE", "SECRET"})

CLASSIFICATION_SEVERITY: dict[str, int] = {
    "PUBLIC": 0,
    "INTERNAL": 1,
    "SENSITIVE": 2,
    "SECRET": 3,
}

_SEVERITY_TO_LABEL: dict[int, str] = {v: k for k, v in CLASSIFICATION_SEVERITY.items()}


def normalize_classification(classification: str | None) -> str:
    """Normalize a classification label, failing closed to INTERNAL on missing/invalid input."""
    if not classification or not isinstance(classification, str):
        return "INTERNAL"
    upper = classification.strip().upper()
    if upper not in VALID_CLASSIFICATIONS:
        return "INTERNAL"
    return upper


def classification_severity(classification: str | None) -> int:
    """Return numeric severity for a classification (missing/invalid -> INTERNAL = 1)."""
    return CLASSIFICATION_SEVERITY[normalize_classification(classification)]


def max_classification(*classifications: str | None) -> str:
    """Return the highest-severity classification among the provided labels.

    Monotonic guarantee: the result is never lower than any normalized input.
    Defaults to INTERNAL if no arguments are provided.
    """
    if not classifications:
        return "INTERNAL"
    highest = 0
    for c in classifications:
        sev = classification_severity(c)
        if sev > highest:
            highest = sev
    return _SEVERITY_TO_LABEL.get(highest, "INTERNAL")


def compute_effective_classification(classifications: Iterable[str | None]) -> str:
    """Compute dominant classification across an iterable of labels.

    Returns INTERNAL if the iterable is empty.
    """
    items = list(classifications)
    if not items:
        return "INTERNAL"
    return max_classification(*items)
