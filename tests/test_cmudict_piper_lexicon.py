"""Tests for the GPL-free CMUdict-to-Piper-IPA lexicon builder."""

from __future__ import annotations

from pathlib import Path

from tools.voice.build_cmudict_piper_lexicon import (
    PICO_SUPPLEMENT,
    arpabet_to_ipa,
    build_lexicon_entries,
    write_pipe_lexicon,
)


def test_arpabet_to_ipa_converts_vowels_consonants_and_stress() -> None:
    assert arpabet_to_ipa(["T", "AE1", "S", "K"]) == ["t", "ˈ", "æ", "s", "k"]
    assert arpabet_to_ipa(["AH0", "ER0"]) == ["ə", "ɚ"]
    # Stressed ER1/ER2 preserve General American rhoticity via 'ɜːɹ' because 'ɝ' is absent from Piper tokens.txt
    assert arpabet_to_ipa(["S", "ER1", "V", "AH0", "S"]) == ["s", "ˈ", "ɜ", "ː", "ɹ", "v", "ə", "s"]
    assert arpabet_to_ipa(["W", "ER2", "K"]) == ["w", "ˌ", "ɜ", "ː", "ɹ", "k"]
    # Diphthongs and affricates (split because combined 'tʃ'/'dʒ' are absent from tokens.txt)
    assert arpabet_to_ipa(["CH", "AY1", "JH", "OW1"]) == ["t", "ʃ", "ˈ", "a", "ɪ", "d", "ʒ", "ˈ", "o", "ʊ"]
    assert arpabet_to_ipa(["AW1", "EY1", "OY1"]) == ["ˈ", "a", "ʊ", "ˈ", "e", "ɪ", "ˈ", "ɔ", "ɪ"]
    # PICO-authored MIT supplemental entries match General American IPA
    assert PICO_SUPPLEMENT["pico"] == ["p", "ˈ", "i", "ː", "k", "o", "ʊ"]
    assert PICO_SUPPLEMENT["async"] == ["e", "ɪ", "s", "ˈ", "ɪ", "ŋ", "k"]
    assert arpabet_to_ipa(["BAD!"]) is None


def test_build_lexicon_entries_uses_pipe_format_and_flags_bad_tokens(tmp_path: Path) -> None:
    cmudict = tmp_path / "cmudict.dict"
    cmudict.write_text(
        ";;; comment\ntask T AE1 S K # inline comment\ntask(2) T AA1 S K\napproved AH0 P R UW1 V D\n",
        encoding="utf-8",
    )
    allowed = {"t", "ˈ", "æ", "s", "k", "ə", "p", "ɹ", "u", "ː", "v", "d", "i", "o", "ʊ", "e", "ɪ", "ŋ"}
    entries, bad = build_lexicon_entries(cmudict, allowed)
    assert bad == []
    assert entries["task"] == ["t", "ˈ", "æ", "s", "k"]
    for word in PICO_SUPPLEMENT:
        assert word in entries

    out = tmp_path / "lex.txt"
    digest = write_pipe_lexicon(entries, out)
    assert len(digest) == 64
    lines = out.read_text(encoding="utf-8").splitlines()
    assert all(" || " in line for line in lines)
    assert "task || t ˈ æ s k" in lines

    _, bad_missing = build_lexicon_entries(cmudict, {"t"})
    assert "ˈ" in bad_missing


def test_full_cmudict_corpus_reproduces_pinned_v2_hash(tmp_path: Path) -> None:
    """Conditional full-corpus check locking the pinned v2 rhotic lexicon hash when staged in TEMP."""
    import os

    import pytest

    from tools.voice.build_cmudict_piper_lexicon import (
        CMUDICT_DICT_SHA256,
        CMUDICT_LICENSE_SHA256,
        EXPECTED_ENTRY_COUNT,
        EXPECTED_OUTPUT_SHA256,
        sha256_file,
    )

    proto = Path(os.environ.get("TEMP", "")) / "PICO-P11-3-sherpa-prototype"
    cmudict = proto / "clean-lexicon" / "cmudict.dict"
    lic = proto / "clean-lexicon" / "CMUDICT_LICENSE.txt"
    tokens = proto / "piper-ljspeech-v1" / "vits-piper-en_US-ljspeech-medium" / "tokens.txt"
    if not (cmudict.is_file() and lic.is_file() and tokens.is_file()):
        pytest.skip("Staged CMUdict/Piper TEMP assets not present on this host")

    assert sha256_file(cmudict) == CMUDICT_DICT_SHA256
    assert sha256_file(lic) == CMUDICT_LICENSE_SHA256
    allowed = {
        line.split()[0] for line in tokens.read_text(encoding="utf-8").splitlines() if line.strip() and line.split()
    }
    entries, bad_tokens = build_lexicon_entries(cmudict, allowed)
    assert bad_tokens == []
    assert len(entries) == EXPECTED_ENTRY_COUNT
    out = tmp_path / "lexicon-v2.txt"
    assert write_pipe_lexicon(entries, out) == EXPECTED_OUTPUT_SHA256
    assert out.stat().st_size == 4250051
