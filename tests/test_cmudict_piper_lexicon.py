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
