"""Deterministic, GPL-free CMUdict-to-Piper-IPA lexicon builder for sherpa-onnx v2.0.4.

Converts the immutable BSD-2-Clause CMU Pronouncing Dictionary (``cmudict.dict``)
into ``sherpa-onnx``'s mandatory ``word || space-separated IPA phones`` format
strictly within ``en_US-ljspeech-medium/tokens.txt``.

No eSpeak NG data, ``en_list``, or GPL-derived dictionary material is used.
"""

from __future__ import annotations

import argparse
import hashlib
import re
from pathlib import Path

CMUDICT_COMMIT = "74790861f652b15e4ac49015a90074ad62a27690"
CMUDICT_DICT_SHA256 = "81917843c7f44ce2b094ac63873c2c7a4cf802040792c455ba3ca406891c3d22"
CMUDICT_LICENSE_SHA256 = "bd4ce8e44170a5f9f481310ca85c51de3c4f851a65e679b40e603b143bd3542a"
EXPECTED_OUTPUT_SHA256 = "1bdc335656c6d95200ceee252c1ccc1cf2b9c824bf0892896724e6ca1a0ac42c"
EXPECTED_ENTRY_COUNT = 126053

# Pure ARPAbet -> IPA linguistic correspondence (zero eSpeak/GPL source data).
_CONSONANTS: dict[str, list[str]] = {
    "B": ["b"],
    "CH": ["t", "ʃ"],
    "D": ["d"],
    "DH": ["ð"],
    "F": ["f"],
    "G": ["ɡ"],
    "HH": ["h"],
    "JH": ["d", "ʒ"],
    "K": ["k"],
    "L": ["l"],
    "M": ["m"],
    "N": ["n"],
    "NG": ["ŋ"],
    "P": ["p"],
    "R": ["ɹ"],
    "S": ["s"],
    "SH": ["ʃ"],
    "T": ["t"],
    "TH": ["θ"],
    "V": ["v"],
    "W": ["w"],
    "Y": ["j"],
    "Z": ["z"],
    "ZH": ["ʒ"],
}

_VOWELS: dict[str, list[str]] = {
    "AA": ["ɑ", "ː"],
    "AE": ["æ"],
    "AH": ["ʌ"],
    "AO": ["ɔ", "ː"],
    "AW": ["a", "ʊ"],
    "AY": ["a", "ɪ"],
    "EH": ["ɛ"],
    "ER": ["ɜ", "ː"],
    "EY": ["e", "ɪ"],
    "IH": ["ɪ"],
    "IY": ["i", "ː"],
    "OW": ["o", "ʊ"],
    "OY": ["ɔ", "ɪ"],
    "UH": ["ʊ"],
    "UW": ["u", "ː"],
}

_STRESS: dict[str, str | None] = {"1": "ˈ", "2": "ˌ", "0": None}

# PICO-authored MIT supplement for technical/project terms absent from CMUdict.
PICO_SUPPLEMENT: dict[str, list[str]] = {
    "pico": ["p", "ˈ", "i", "ː", "k", "o", "ʊ"],
    "async": ["e", "ɪ", "s", "ˈ", "ɪ", "ŋ", "k"],
}


def sha256_file(path: Path) -> str:
    """Return lowercase hexadecimal SHA-256 digest of ``path``."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def arpabet_to_ipa(phones: list[str]) -> list[str] | None:
    """Convert a sequence of ARPAbet symbols into Piper IPA token strings."""
    out: list[str] = []
    for phone in phones:
        match = re.fullmatch(r"([A-Z]+)([012]?)", phone)
        if not match:
            return None
        base, stress = match.group(1), match.group(2)
        if base in _CONSONANTS:
            out.extend(_CONSONANTS[base])
        elif base in _VOWELS:
            if base == "AH" and stress == "0":
                out.append("ə")
            elif base == "ER" and stress == "0":
                out.append("ɚ")
            elif base == "ER":
                # Piper's tokens.txt omits 'ɝ'; append 'ɹ' to preserve General American rhoticity.
                marker = _STRESS.get(stress)
                if marker:
                    out.append(marker)
                out.extend(["ɜ", "ː", "ɹ"])
            else:
                marker = _STRESS.get(stress)
                if marker:
                    out.append(marker)
                out.extend(_VOWELS[base])
        else:
            return None
    return out


def build_lexicon_entries(
    cmudict_path: Path,
    allowed_tokens: set[str],
    *,
    supplement: dict[str, list[str]] | None = None,
) -> tuple[dict[str, list[str]], list[str]]:
    """Parse ``cmudict.dict`` and return ``(entries, invalid_tokens)``."""
    entries: dict[str, list[str]] = {}
    bad_tokens: set[str] = set()

    for raw_line in cmudict_path.read_text(encoding="utf-8").splitlines():
        if not raw_line or raw_line.startswith(";;;"):
            continue
        line = raw_line.split("#", 1)[0].strip()
        parts = line.split()
        if len(parts) < 2:
            continue
        word = re.sub(r"\(\d+\)$", "", parts[0]).lower()
        if word in entries:
            continue
        ipa = arpabet_to_ipa(parts[1:])
        if not ipa:
            continue
        for tok in ipa:
            if tok not in allowed_tokens:
                bad_tokens.add(tok)
        entries[word] = ipa

    active_supplement = PICO_SUPPLEMENT if supplement is None else supplement
    for word, ipa in active_supplement.items():
        for tok in ipa:
            if tok not in allowed_tokens:
                bad_tokens.add(tok)
        entries[word] = list(ipa)

    return entries, sorted(bad_tokens)


def write_pipe_lexicon(entries: dict[str, list[str]], output_path: Path) -> str:
    """Write ``word || space-separated phones`` lines (LF) and return SHA-256."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="\n") as fh:
        for word in sorted(entries):
            fh.write(f"{word} || {' '.join(entries[word])}\n")
    return sha256_file(output_path)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build clean CMUdict-only Piper IPA lexicon for sherpa-onnx.")
    parser.add_argument("--cmudict", type=Path, required=True, help="Path to immutable cmudict.dict file.")
    parser.add_argument("--cmudict-license", type=Path, required=True, help="Path to CMUdict LICENSE file.")
    parser.add_argument("--tokens", type=Path, required=True, help="Path to Piper voice tokens.txt.")
    parser.add_argument("--output", type=Path, required=True, help="Destination path for generated lexicon.")
    parser.add_argument(
        "--skip-hash-check",
        action="store_true",
        help="Skip pinned CMUdict source hash verification (for test fixtures only).",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    if not args.skip_hash_check:
        dict_sha = sha256_file(args.cmudict)
        lic_sha = sha256_file(args.cmudict_license)
        if dict_sha != CMUDICT_DICT_SHA256:
            raise SystemExit(f"cmudict.dict SHA-256 mismatch: {dict_sha} != {CMUDICT_DICT_SHA256}")
        if lic_sha != CMUDICT_LICENSE_SHA256:
            raise SystemExit(f"CMUdict LICENSE SHA-256 mismatch: {lic_sha} != {CMUDICT_LICENSE_SHA256}")

    allowed_tokens = {
        line.split()[0]
        for line in args.tokens.read_text(encoding="utf-8").splitlines()
        if line.strip() and line.split()
    }
    entries, bad_tokens = build_lexicon_entries(args.cmudict, allowed_tokens)
    if bad_tokens:
        raise SystemExit(f"Generated lexicon contains tokens missing from tokens.txt: {bad_tokens}")

    out_sha = write_pipe_lexicon(entries, args.output)
    print(f"ENTRIES={len(entries)} SIZE={args.output.stat().st_size} SHA256={out_sha}")
    if not args.skip_hash_check and (len(entries) != EXPECTED_ENTRY_COUNT or out_sha != EXPECTED_OUTPUT_SHA256):
        raise SystemExit(
            f"Unexpected output: entries={len(entries)} (expected {EXPECTED_ENTRY_COUNT}), "
            f"sha256={out_sha} (expected {EXPECTED_OUTPUT_SHA256})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
