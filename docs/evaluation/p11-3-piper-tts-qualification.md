# P11.3 Stage 4 — Piper LJSpeech + Clean CMUdict Lexicon Evidence

> **Status**: Engineering candidate evidence for PR #158 (`feat/p11-3-4-sherpa-onnx-tts-adapter`).
> **Production adapters remain disabled**: both `SherpaOnnxTextToSpeechAdapter.is_available()` and `LocalWhisperSpeechToTextAdapter.is_available()` return `False`.
> **No model binaries, runtime DLLs, or generated audio are committed to Git.** Binary assets listed below reside in TEMP (`%TEMP%\PICO-P11-3-sherpa-prototype\`) and are **not** bundled in the current `20,096,698`-byte CI NSIS installer.

## 1. Selected Candidate & Explicit Exclusions

| Asset | Tracked vs TEMP | Size (bytes) | SHA-256 | License |
| --- | --- | ---: | --- | --- |
| `tools/voice/build_cmudict_piper_lexicon.py` | **Tracked** | — | — | PICO MIT |
| `docs/licenses/THIRD_PARTY_NOTICES-voice.txt` | **Tracked** | — | — | Draft notice |
| `sherpa-onnx-c-api.dll` (v2.0.4) | TEMP-only | 5,864,960 | `31e8f5556639c8688dee865499f7684f40751bf4b7ffbc506bfdd5d1181991e4` | Apache-2.0 |
| `onnxruntime.dll` | TEMP-only | 17,799,168 | `7f66f939a881baf4f46a2216496798edf4a1429878b646d12674aa62f27d8a25` | MIT |
| `onnxruntime_providers_shared.dll` | TEMP-only | 104,960 | `551d0e1fe4c227d8542314ba718d52f4379e0c7bfe729a37c59833a884e27b4d` | MIT |
| Upstream `en_US-ljspeech-medium.onnx` (`rhasspy/piper-voices@v1.0.0`) | TEMP-only | 63,531,379 | `6f52a751e2349abe7a76735eb09dc1875298c77ea2342ffd2fef79ff81b87f22` | Public Domain (Bryce Beattie) |
| Sherpa-compatible `en_US-ljspeech-medium.onnx` (+128 B metadata) | TEMP-only | 63,531,507 | `8ceba58a4b540d4e7e7e24ad079cf0d92762a4fd334e059f12940787c6c37b3d` | Public Domain (bytes `[0:63531379]` identical) |
| `tokens.txt` | TEMP-only | 940 | `ef3a7e4a8d1af0c9d4dc45aaae1a6242ebe24a7ed6f3d025a49eb29682784c6d` | Phone-set map |
| `lexicon-en-us-cmudict-clean-pipe.txt` (126,053 entries, `word \|\| phones`, rhotic `ER1`/`ER2`→`ɜːɹ`) | TEMP-only (reproducible) | 4,250,051 | `1bdc335656c6d95200ceee252c1ccc1cf2b9c824bf0892896724e6ca1a0ac42c` | BSD-2-Clause (`cmudict@74790861...`) + MIT (2 words) |
| Whisper STT baseline (5 DLLs + `ggml-base.en-q8_0.bin`) | Local `%LOCALAPPDATA%\PICO\` | 84,845,619 | (canonical baseline) | MIT |

**Excluded assets**:
- `vits-icefall-en_US-ljspeech-medium` (trained weight license unresolved on Hugging Face).
- `vits-piper-en_US-lessac-medium` (Blizzard 2013 non-commercial terms).
- `sherpa-onnx` `lexicon-en-us.txt` (contains GPL-3.0 `espeak-ng` `dictsource/en_list` entries).
- `espeak-ng-data/`, `en_US-ljspeech-medium.onnx.json`, and `piper-phonemize`/Piper GPL runtime (not required at runtime).

## 2. Clean-Lexicon Benchmark Evidence (Historical v1 Lexicon, Non-Qualification)

> **v1 / v2 Distinction**: The table below was measured with the **superseded non-rhotic v1 lexicon** (`d71359e572f8166608351677bcc6d02d66f61a7bbeecf52c60799d4df58066af`, `4,235,507` B) before the `ER1`/`ER2` → `ɜːɹ` rhoticity fix (`4,840` primary words updated). It is **not** a v2 (`1bdc335656c6d95200ceee252c1ccc1cf2b9c824bf0892896724e6ca1a0ac42c`, `4,250,051` B) qualification result.

Exact non-skipped v2 CLI reproduction command:

```powershell
python tools/voice/build_cmudict_piper_lexicon.py `
  --cmudict "$env:TEMP\PICO-P11-3-sherpa-prototype\clean-lexicon\cmudict.dict" `
  --cmudict-license "$env:TEMP\PICO-P11-3-sherpa-prototype\clean-lexicon\CMUDICT_LICENSE.txt" `
  --tokens "$env:TEMP\PICO-P11-3-sherpa-prototype\piper-ljspeech-v1\vits-piper-en_US-ljspeech-medium\tokens.txt" `
  --output "$env:TEMP\PICO-P11-3-sherpa-prototype\clean-lexicon\repro-v2.txt"
```

Measured on `Windows-11-10.0.26300-SP0`, commit `5fbc431bac4ac476b4f1ab00d50a415a69fe0a0e`, `num_threads=4`, `max_clause_chars=90`, `max_queue_size=4`, **without** resident Ollama `qwen3.5:2b`, under host memory pressure (`1021.19 MiB` free RAM at run time). Cold init (separate): `1827.31 ms`.

| Prompt | Chunks | Dur (s) | Cold TTFAC (ms) | Cold RTF | Warm20 Native P50/P90/P95 (ms) | Warm20 TTFAC P50/P90/P95 (ms) | Warm20 RTF P50/P90/P95 |
| --- | ---: | ---: | ---: | ---: | --- | --- | --- |
| `short` | 1 | 1.080 | 54.2 | 0.0504 | 87.4 / 94.0 / 97.0 | 100.5 / 105.2 / 107.3 | 0.0927 / 0.1005 / 0.1012 |
| `conversational` | 1 | 4.298 | 400.6 | 0.0950 | 368.2 / 476.2 / 485.0 | **424.4 / 515.0 / 528.2** | 0.0964 / 0.1193 / 0.1210 |
| `technical` | 3 | 9.578 | 246.3 | 0.0848 | 202.9 / 213.7 / 215.3 | 225.0 / 237.4 / 238.2 | 0.0879 / 0.0977 / 0.0980 |
| `numbers_punct` | 5 | 13.165 | 232.1 | 0.0977 | 108.1 / 154.8 / 160.2 | 122.2 / 171.4 / 182.6 | 0.0607 / 0.0782 / 0.0854 |
| `cmd_short_1s` | 1 | 0.998 | 46.8 | 0.0442 | 47.0 / 56.1 / 62.2 | 53.4 / 62.8 / 71.0 | 0.0544 / 0.0648 / 0.0671 |
| `cmd_query_3s` | 1 | 3.525 | 280.5 | 0.0850 | 241.0 / 298.4 / 303.1 | 272.7 / 330.2 / 337.0 | 0.0812 / 0.0959 / 0.0962 |
| `cmd_workflow_5s` | 1 | 4.970 | 379.4 | 0.0769 | 359.0 / 376.5 / 380.5 | 404.5 / 430.7 / 431.5 | 0.0805 / 0.0839 / 0.0856 |
| `cmd_dictation_10s` | 3 | 11.105 | 231.4 | 0.0722 | 211.1 / 232.5 / 233.6 | 238.9 / 265.1 / 273.0 | 0.0762 / 0.0830 / 0.0848 |

- All 8 prompts pass `RTF_synth <= 0.15` (max P95 `0.1210`).
- 7 of 8 prompts pass `TTFAC < 500 ms`; `conversational` exceeded `500 ms` at P90/P95 (`515.0 / 528.2 ms`).
- Re-run deferred until host snapshot satisfies both `free RAM > 1536 MiB` and `commit headroom > 4.94 GiB` (latest snapshot: `3331.15 MiB` free RAM, **`3.19 GiB` commit headroom**).

## 3. Canonical Gate Matrix

| Gate | Status | Evidence / Remaining Requirement |
| --- | --- | --- |
| `GATE-VOICE-01` | **PASS** (historical) | Whisper STT RTF `0.2437` |
| `GATE-VOICE-02` | **NOT RUN / BLOCKED** | `docs/evaluation/voice_corpus_manifest.json` remains `PENDING_RECORDINGS` (4 canonical commands from one consenting human speaker) |
| `GATE-VOICE-03` | **NOT PASSED** | `conversational` warm TTFAC P90/P95 `515.0 / 528.2 ms` (> 500 ms); rerun blocked on commit headroom `> 4.94 GiB` |
| `GATE-VOICE-04` | **BLOCKED** | Ollama offline; fresh owner auth required before any model-load POST |
| `GATE-VOICE-05` | **FAIL** (historical preserved) | 2026-11-18 min avail RAM `863.1 MB <= 1536 MiB`; concurrent rerun blocked on headroom + Ollama auth |
| `GATE-VOICE-06` | **BLOCKED** | Non-elevated shell; requires Admin ETW file audit + owner auth |
| `GATE-VOICE-07` | **BLOCKED** | Non-elevated shell; requires Admin ETW DNS/TCPIP audit + owner auth |
| `GATE-VOICE-08` | **NOT PASSED** | Preliminary unbundled subtotal `176,397,205` B (`91,551,586` B TTS + `84,845,619` B STT); current CI NSIS artifact (`20,096,698` B) excludes both payloads. Real local NSIS build awaits owner auth |
| `GATE-VOICE-09` | **PASS (Prototype)** | Fail-closed safety & barrier-synchronized cancellation verified in tests |
| `GATE-VOICE-10` | **NOT PASSED** | Clean GPL-free chain documented (`Apache-2.0` + `MIT` + `Public Domain` + `BSD-2-Clause`); awaiting owner/legal review and sign-off |
