# PICO — Local STT (whisper.cpp) Hardware Qualification Report (Stage 2 Prototype)

> [!IMPORTANT]
> **Latest Stage 2 Qualification Execution (2026-12-07)**: See [Section 7](#7-stage-2-hardware-qualification-execution-2026-12-07) below for the December 7, 2026 benchmark execution on commit `6fc1342f976d187ab316d7a8c3d879dfe389ef32`. **Overall Stage 2 Verdict: BLOCKED / INCOMPLETE — DO NOT PROMOTE TO STAGE 3.** `GATE-VOICE-01` (PASS, RTF `0.2147`) and `GATE-VOICE-09` (PASS prototype) passed, `GATE-VOICE-08` interim footprint (`80.92 MiB` / `84.85 MB`) is within budget, while `GATE-VOICE-02` (`NOT RUN`, `PENDING_RECORDINGS`), `GATE-VOICE-04` (`NOT RUN`, Ollama `qwen3.5:2b` not resident), `GATE-VOICE-05` (`FAIL` — November 18 concurrent-load failure at `863.1 MB <= 1536 MiB` preserved), and mandatory Step B privacy gates `GATE-VOICE-06` (`NOT RUN` — zero raw-audio disk persistence & mutable capture buffer zeroization; elevated ETW minifilter and buffer zeroization result missing) and `GATE-VOICE-07` (`NOT RUN` — elevated ETW DNS audit unavailable; cannot be waived by owner approval alone) block Stage 3 promotion. `LocalWhisperSpeechToTextAdapter.is_available()` remains `False`.

## Historical Execution 1 — 2026-11-18 Stage 2 Prototype Run

- **Date**: 2026-11-18T10:39:20.039817+00:00
- **Commit**: `39700780f3c1d978a64f46ec14baa763b2d5c445`
- **Milestone**: P11.3.2 Stage 2 Native Whisper Qualification Prototype
- **Status**: Stage 2 Prototype — Incomplete / Partial Qualification
- **Host Hardware**: Intel64 Family 6 Model 186 Stepping 2, GenuineIntel
- **CPU Topology**: Intel Core i5-13420H (8 physical cores: 4P + 4E, 12 logical processors)
- **Execution Target**: CPU-only (4 threads, AVX2 enabled, GPU disabled)
- **Scheduler Note**: Inference configured with 4 worker threads; scheduler affinity was not explicitly bound to P-cores.
- **Responsiveness Note**: FastAPI event loop responsiveness and capture stream continuity under concurrent load were not measured during this prototype benchmark and are marked NOT RUN.
- **Runtime Engine**: whisper.cpp 1.9.5-dev
- **Model**: `ggml-base.en-q8_0.bin` (77.99 MB, SHA-256: `a4d4a0768075e13c...`)
- **Corpus Manifest**: `docs/evaluation/voice_corpus_manifest.json`

---

## 1. Executive Summary & Qualification Gates

| Gate ID | Area / Gate | Required Threshold | Measured Result | Qualification Status |
|---|---|---|---|---|
| `GATE-VOICE-01` | **STT Latency** | RTF <= 0.30 (5s audio in <= 1.5s) | 5s sample 'audio_cmd_workflow_5s.wav': End-to-End P50=1.1992s (RTF=0.2437), P90=1.2432s, P95=1.2432s, Max=1.2432s; Native-only P50=1.1817s (RTF=0.2402), P90=1.2268s, P95=1.2268s, Max=1.2268s [Breakdown: WAV parse=0.06ms, PCM norm=2.56ms, C buf=6.3ms, Native=1154.46ms] | **PASS** |
| `GATE-VOICE-02` | **STT Accuracy (WER)** | STT WER <= 12.0% on conversational English commands across Option B human corpus ($N_{\text{total}} = 49\text{ reference words}$) | Preliminary real-speech aggregate WER=2.67% (Macro WER=8.33%, CER=6.41%) across historical mixed real-speech fixtures (5 JFK speech slices + 1 Vosk digit sequence; 75 total reference words, 2 edits); smoke commands (Windows SAPI) WER=0.0%. Qualification marked NOT RUN because the canonical command corpus ($N_{\text{total}} = 49\text{ words}$) has not been evaluated with human conversational speech and verified reference transcripts under Option B. The 49-word denominator is established, but formal evaluation remains pending until all four human recordings are provided. | NOT RUN |
| `GATE-VOICE-03` | **TTS Latency** | TTFAC < 500ms; RTF_synth <= 0.15 | Deferred to Milestone P11.3 Stage 4 (Piper/sherpa-onnx qualification) | NOT RUN |
| `GATE-VOICE-04` | **Single-Model GPU VRAM** | VRAM Delta = 0 MiB (preserves Ollama LLM residency) | Historical observation: CPU isolation observed (0 MiB additional VRAM at sampled checkpoints; initial=2495 MiB, peak=2495 MiB, final=2495 MiB across 102 observations) and tag 'qwen3.5:2b' was reported GPU-resident (1772.9 MiB). Full co-residency qualification marked NOT RUN because model artifact digest continuity was not established by the historical benchmark run. | NOT RUN |
| `GATE-VOICE-05` | **System RAM Ceiling** | Peak Working Set strictly < 450 MiB (471,859,200 bytes) and Available System RAM strictly > 1536 MiB (1,610,612,736 bytes) under concurrent load | Min Available System RAM 863.1 MB <= 1536.0 MiB threshold (Private Bytes: 810.29 MB across 2115 continuous samples); Peak WS 331.95 MB (< 450 MiB) | FAIL |
| `GATE-VOICE-06` | **Disk Retention** | 0 raw-audio bytes persisted to disk | 0 raw audio files created in process temp/working directories; independent kernel ETW minifilter filesystem audit unavailable without administrative elevation | NOT RUN |
| `GATE-VOICE-07` | **Network Egress** | 0 outbound socket connections & 0 DNS queries | 0 active socket connections detected for PID 32972; kernel ETW DNS-client activity tracing unavailable without elevation | NOT RUN |
| `GATE-VOICE-08` | **Packaging Bounds** | Combined voice subsystem footprint < 350 MB decimal (350,000,000 bytes) | STT Prototype: 80.92 MiB (~84.85 MB decimal, 84,845,619 bytes; Binaries: 3,063,808 bytes [~2.92 MB], Model: 81,781,811 bytes [~77.99 MiB / ~81.78 MB]). Evaluated as informational interim measurement (~24% of budget) for Stage 3; full combined STT+TTS voice subsystem release packaging gate deferred to Stage 4. | NOT RUN (Interim Compliant) |
| `GATE-VOICE-09` | **Fail-Closed Safety** | Deterministic typed exception on missing or corrupted artifact | Verified: missing model, truncated header, cryptographic SHA-256 digest mismatch, and missing runtime fail closed in isolated prototype fixtures (prototype pass; does not imply production adapter qualification, which requires Step D integrated testing). | **PASS (Prototype)** |
| `GATE-VOICE-10` | **License Review** | Resolution of Piper GPL-3.0 redistribution compatibility or adoption of sherpa-onnx (Apache 2.0) | STT prototype components pass MIT review (whisper.cpp engine MIT, OpenAI Whisper weights MIT), satisfying the Stage 3 component licensing prerequisite. Overall GATE-VOICE-10 marked NOT RUN pending resolution of Piper TTS licensing (GPL-3.0 in active fork vs. MIT / Apache-2.0 fallback) for Stage 4. | NOT RUN |

---

## 2. Benchmark Results Across Test Corpus

| Audio Sample | Type | Duration | E2E P50 | Native P50 | E2E P90 | E2E P95 | E2E Max | E2E RTF | Native RTF | WER (%) | CER (%) | Emitted Transcript |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `audio_cmd_dictation_10s.wav` | synthetic_smoke | 11.025s | 1.224s | 1.1902s | 1.301s | 1.301s | 1.301s | **0.111** | 0.108 | 0.0% | 0.0% | "We need to verify the database migrations, ensure all foreign key constraints are enabled, and check that the memory service cleans up expired working memories automatically." |
| `audio_cmd_query_3s.wav` | synthetic_smoke | 3.405s | 1.068s | 1.0586s | 1.0985s | 1.0985s | 1.0985s | **0.3136** | 0.3109 | 0.0% | 0.0% | "What tasks are currently waiting for my approval?" |
| `audio_cmd_short_1s.wav` | synthetic_smoke | 1.775s | 1.0286s | 1.0228s | 1.0622s | 1.0622s | 1.0622s | **0.5795** | 0.5762 | 0.0% | 0.0% | "Pico Stop" |
| `audio_cmd_workflow_5s.wav` | synthetic_smoke | 4.92s | 1.1992s | 1.1817s | 1.2432s | 1.2432s | 1.2432s | **0.2437** | 0.2402 | 0.0% | 0.0% | "Summarize the latest system logs and create a new draft task for review." |
| `jfk.wav` | real_speech | 11.0s | 1.1922s | 1.1533s | 1.3096s | 1.3096s | 1.3096s | **0.1084** | 0.1048 | 0.0% | 0.0% | "And so my fellow Americans, ask not what your country can do for you, ask what you can do for your country." |
| `jfk_dictation_10s.wav` | real_speech | 10.0s | 1.223s | 1.1829s | 1.3008s | 1.3008s | 1.3008s | **0.1223** | 0.1183 | 0.0% | 0.0% | "And so my fellow Americans, ask not what your country can do for you, ask what you can do for your country." |
| `jfk_query_3s.wav` | real_speech | 3.2s | 1.1047s | 1.0958s | 1.3679s | 1.3679s | 1.3679s | **0.3452** | 0.3424 | 0.0% | 0.0% | "And so, my fellow Americans!" |
| `jfk_short_1s.wav` | real_speech | 1.5s | 1.1287s | 1.1232s | 1.4561s | 1.4561s | 1.4561s | **0.7525** | 0.7488 | 50.0% | 38.5% | "And so I felt" |
| `jfk_workflow_5s.wav` | real_speech | 5.1s | 1.0766s | 1.0569s | 1.1738s | 1.1738s | 1.1738s | **0.2111** | 0.2072 | 0.0% | 0.0% | "And so my fellow Americans, ask not!" |
| `vosk_digits.wav` | real_speech | 8.308s | 1.1452s | 1.1158s | 1.2863s | 1.2863s | 1.2863s | **0.1378** | 0.1343 | 0.0% | 0.0% | "1 0 0 0 1 90210 01803" |

---

## 3. Accuracy Metrics Breakdown

- **Historical Mixed Real-Speech Aggregate WER**: 2.67% (2 edits / 75 total reference words across 5 JFK speech slices + 1 vosk_digits.wav numeric recording)
- **Historical Mixed Real-Speech Macro-Average WER**: 8.33% (unweighted mean across the 6 mixed real-speech fixtures)
- **Historical Mixed Real-Speech Macro-Average CER**: 6.41%
- **Synthetic Commands Smoke WER**: 0.0% (Windows SAPI smoke test; reported separately from real speech)

> [!NOTE]
> **Canonical Option B Corpus & Formal WER Status**:
> The canonical command reference word count is formally established at exactly **49 reference words** across the four canonical commands ($2 + 8 + 13 + 26 = 49\text{ words}$, with command 4 having 26 words).
> Formal Word Error Rate ($\text{WER}$) for `GATE-VOICE-02` can **only** be calculated when all four natural human audio recordings are provided under Option B.
> Historical mixed real-speech prototype fixtures (5 JFK speech slices + 1 Vosk digit sequence, 75 total reference words) and synthetic Windows SAPI smoke clips represent distinct preliminary evaluation datasets; their edit counts and error metrics must **never** be cross-conflated with or transferred onto the canonical Option B command corpus.
> Consequently, `GATE-VOICE-02` remains strictly **`NOT RUN`**.

---

## 4. Hardware & Resource Telemetry

- **Cold Start Initialization Time**: 0.2481s (PicoWhisperEngine.__init__() - full constructor: artifact SHA-256 verification, DLL load, native context prep)
- **Peak Working Set Memory**: 331.95 MB
- **Minimum Available System RAM**: 863.1 MB (threshold strictly $> 1536\text{ MiB}$ [`1,610,612,736 bytes`], continuously sampled across 2115 intervals)
- **Initial GPU VRAM**: 2495 MiB
- **Peak GPU VRAM Observed**: 2495 MiB (102 observations, sampled per iteration (~every 1s))
- **Final GPU VRAM**: 2495 MiB
- **Maximum GPU VRAM Delta**: 0 MiB
- **Ollama LLM Co-Residency**: Model 'qwen3.5:2b' (Canonical PICO local-small LLM model tag) resident in GPU VRAM (1772.9 MiB)
- **Average Real-Time Factor (E2E RTF)**: **0.2925**

---

## 5. Architectural Invariants Verification

1. **Zero Raw-Audio Disk Retention**: Evaluated in-memory pointer pipeline. 0 audio files found in process temporary directories. Full OS kernel minifilter audit marked NOT RUN.
2. **Zero Cloud Egress**: Monitored socket connections for PID. Full kernel ETW DNS tracing marked NOT RUN.
3. **In-Memory Buffer Zeroization**: Best-effort zeroization scrubs mutable application arrays (ctypes float arrays, lists, bytearrays). Immutable Python objects and native C++ heap buffers are freed upon context teardown.
4. **Fail-Closed Protection**: Verified immediate typed exceptions upon missing model, truncated model header, cryptographic SHA-256 digest mismatch, and missing runtime in isolated fixtures.
5. **Production Boundary**: Production adapter (`LocalWhisperSpeechToTextAdapter`) remains strictly disabled (`is_available() == False`) and fails closed.

---

## 6. Stage 3 Readiness Assessment & Preflight Audit

- **Audit Date**: 2026-11-18T22:30:00+05:30
- **Audited Main Commit**: `6f39fd74dce5c30850792d55993ab30b1873c8fd`
- **Evaluation Target**: Milestone P11.3 Stage 3 (Local STT Runtime Integration) Readiness

### 6.1 Resource Preflight Telemetry

A non-invasive, read-only preflight inspection of host memory and compute resources was conducted:

| Metric | Measured Value | Qualification Threshold | Compliance Assessment |
|---|---|---|---|
| **Total System RAM** | 15.64 GB (16,791,048,192 bytes) | 16 GB Physical | Compliant |
| **Available System RAM** | 2.41 GB (2,472.8 MB, 2,592,919,552 bytes) | > 1536 MiB (1,610,612,736 bytes) | Exceeds idle threshold; however, physical test under load historically dipped to 863.1 MB |
| **Dedicated GPU VRAM** | Total: 4,094.0 MiB, Used: 0.0 MiB, Free: 3,892.0 MiB | 0 MiB Voice Consumption | VRAM available; LLM residency unverified |
| **Ollama Model Residency** | 0 models resident (`/api/ps` returned 0 active instances) | `qwen3.5:2b` resident in VRAM | **NOT MET** (`qwen3.5:2b` installed but not resident) |

**Top Host Memory Consuming Processes**:
1. `chrome.exe` (PID 20660): 804.09 MB
2. `MsMpEng.exe` (PID 4268): 768.48 MB
3. `agy.exe` (PID 18160): 706.17 MB
4. `Antigravity IDE.exe` (PIDs 3312, 5756, 23336, 3240, 13084): ~2.25 GB aggregate
5. `vmmemWSL` (PID 6072): 327.51 MB

### 6.2 Pre-Requisite Audit for Stage 3

1. **Canonical Command Corpus & STT Accuracy (`GATE-VOICE-02`)**:
   - Canonical Requirement (ADR 0005 §2.5 & §6; Qualification Protocol §3.1.2 & §7; Proposal 0006 Option B): STT Word Error Rate (WER) $\le 12.0\%$ on conversational English commands across the four canonical human command recordings ($N_{\text{total}} = 49\text{ reference words}$):
     - `audio_cmd_short_1s.wav` ("PICO stop.") ($N=2$ words)
     - `audio_cmd_query_3s.wav` ("What tasks are currently waiting for my approval?") ($N=8$ words)
     - `audio_cmd_workflow_5s.wav` ("Summarize the latest system logs and create a new draft task for review.") ($N=13$ words)
     - `audio_cmd_dictation_10s.wav` ("We need to verify the database migrations, ensure all foreign key constraints are enabled, and check that the memory service cleans up expired working memories automatically.") ($N=26$ words)
   - Manifest Status (`docs/evaluation/voice_corpus_manifest.json`): The current audio fixtures comprise synthetic Windows SAPI TTS clips for the command corpus, alongside 5 slices of a single historical speech (JFK 1961 inaugural address) and 1 single-speaker numeric digit sequence (`vosk_digits.wav`).
   - Per approved Option B, the synthetic SAPI clips serve as automated CI regression smoke fixtures and cannot satisfy formal accuracy qualification. Formal human recordings of the four canonical commands remain PENDING.
   - Status: **NOT RUN** (Accuracy qualification on the canonical command corpus with genuine human conversational speech and verified reference transcripts remains incomplete).

2. **Single-Model GPU VRAM & Co-Residency (`GATE-VOICE-04`)**:
   - Ollama `api/ps` reported 0 active models during preflight.
   - PICO operating rules strictly forbid automated warmup, pulling, or loading of models.
   - In accordance with benchmark Gate 04 evaluation rules, missing model residency results in **NOT RUN**.

3. **RAM Ceiling Under Concurrent Load (`GATE-VOICE-05`)**:
   - While idle available RAM is currently 2,472.8 MB (> 1536 MiB), historical benchmark load testing recorded an available RAM minimum of 863.1 MB under concurrent development load, failing the strictly $> 1536\text{ MiB}$ (`1,610,612,736 bytes`) floor.
   - Status: **FAIL** (Historical qualification failure preserved until full benchmark can be cleanly executed with resident LLM).

4. **Privacy & Elevation Audits (`GATE-VOICE-06` & `GATE-VOICE-07`)**:
   - Current security context verified: `Administrator == False` (non-elevated session).
   - Independent kernel ETW DNS-client activity tracing and filesystem minifilter audits require administrative elevation.
   - In accordance with non-negotiable security boundaries, Windows security controls are preserved without modification.
   - Status: **NOT RUN** (Process-level zero sockets and zero temp disk files confirmed).

### 6.3 Resolution of Stage 3 Promotion-Rule Ambiguity

On 2026-11-20, the project owner approved [Proposal 0006](../decisions/0006-proposal-p11-3-voice-qualification-promotion-rules.md), formally resolving the promotion-rule ambiguity:
- **Promotion Model Reconciliation**: The unified ten-gate matrix has been formally decomposed into sequential milestone stages: Stage 3 (STT Gates 01, 02, 04, 05, 06, 07, 08-interim, 09, and STT component licensing) and Stage 4 (TTS Gates 03, 08-combined, 10, and combined voice re-verification).
- **Clear Operational Lifecycle**: Milestone P11.3 delivery is structured into Step A (owner decisions and normative amendments), Step B (Stage 2 hardware pre-qualification closure), Step C (Stage 3 adapter development authorization), Step D (integrated adapter and privacy qualification), and Step E (production activation).
- **Stage 3 Integration Remains Blocked**: Resolving the promotion-rule ambiguity unblocks the governance path, but does **not** authorize Stage 3 development or activation. The core Stage 3 hardware pre-qualification prerequisites (`GATE-VOICE-02` Accuracy, `GATE-VOICE-04` GPU Co-Residency, `GATE-VOICE-05` RAM Ceiling, and `GATE-VOICE-06`/`07` Privacy) remain failed or incomplete on host hardware.

### 6.4 Stage 3 Authorization Decision

- **DECISION: P11.3 STAGE 3 INTEGRATION IS NOT AUTHORIZED**
- **Rationale**:
  - `GATE-VOICE-02` (STT Accuracy): Canonical command corpus has not been verified with genuine human conversational speech and verified reference transcripts under Option B.
  - `GATE-VOICE-04` (Single-Model GPU VRAM): Ollama LLM was not resident during preflight; same-artifact digest continuity under voice execution was not established.
  - `GATE-VOICE-05` (RAM Ceiling): Available system RAM dipped to 863.1 MB ($\le 1536\text{ MiB}$) during historical physical benchmark load testing, failing the memory headroom ceiling.
  - `GATE-VOICE-06` & `GATE-VOICE-07` (Privacy): Elevated Windows kernel ETW DNS-client and filesystem minifilter trace audits were unavailable.
  - Step B Hardware Pre-Qualification: Must be physically satisfied and accepted before Step C development begins.

---

## 7. Stage 2 Hardware Qualification Execution (2026-12-07)

- **Report Timestamp (UTC)**: `2026-12-07T11:14:54.998568+00:00` (Option B gate evaluation: `2026-12-07T11:17:00.244221+00:00`)
- **Benchmarked Git Commit**: `6fc1342f976d187ab316d7a8c3d879dfe389ef32` (`feature/p11-3-option-b-benchmark`, merged into `main` via PR #106; working tree clean)
- **Origin `main` HEAD at Evaluation**: `e3f9626`
- **Production STT Adapter State**: `LocalWhisperSpeechToTextAdapter.is_available() == False` (`pico/perception/audio/adapter.py`) — fails closed
- **Overall Stage 2 Qualification Verdict**: **BLOCKED / INCOMPLETE — DO NOT PROMOTE TO STAGE 3**

### 7.1 Machine & Runtime Summary

| Component | Measured Value |
|---|---|
| **OS** | `Windows-11-10.0.26300-SP0` |
| **Processor** | `Intel64 Family 6 Model 186 Stepping 2, GenuineIntel` |
| **CPU Topology** | `Intel Core i5-13420H (8 physical cores: 4P + 4E, 12 logical processors)` |
| **Execution Target** | CPU-only (`4` worker threads, `AVX2 = 1`, `F16C = 1`, `FMA = 1`, `OPENMP = 1`, `VITISAI = 0`, `COREML = 0`, `OPENVINO = 0`) |
| **Total System RAM** | `16,013.19 MiB` (`16,397,508 KB` visible; reported as `total_system_ram_mb` in raw telemetry) |
| **GPU** | `NVIDIA GeForce RTX 3050 A Laptop GPU` (`4094 MiB` total VRAM; `0 MiB` used / `3892 MiB` free at preflight) |
| **Python Runtime** | `3.14.7` |
| **Native STT Runtime** | `whisper.cpp` `1.9.5-dev` (`%LOCALAPPDATA%\pico\runtime\bin`) |
| **Cold-Start Init Time** | `0.5788s` (`PicoWhisperEngine.__init__()`) |

### 7.2 Model & Artifact Digests

| Artifact | Identifier | Size (Bytes) | SHA-256 Digest |
|---|---|---|---|
| **STT Model** | `ggml-base.en-q8_0.bin` (`is_canonical: true`) | `81,781,811` (`77.99 MiB`) | `a4d4a0768075e13cfd7e19df3ae2dbc4a68d37d36a7dad45e8410c9a34f8c87e` |
| **Corpus Manifest** | `docs/evaluation/voice_corpus_manifest.json` | — | `247fa3dac8d8c58f8e39e4fd0339f672ab020e16f735a3b28cd3b3f9df2e1608` |
| **Runtime Binaries** | `whisper.dll`, `ggml-cpu.dll`, `ggml-base.dll`, `ggml.dll`, `pico_whisper_shim.dll` | `3,063,808` (`2.92 MiB`) | — |
| **Total Interim STT Footprint** | Binaries + `ggml-base.en-q8_0.bin` | `84,845,619` (`80.92 MiB` / `84.85 MB` decimal) | — |

### 7.3 Corpus Provenance & Missing Option B Evidence

- **Formal Option B Human Accuracy Corpus (`GATE-VOICE-02`)**: **`NOT RUN`** (`manifest_status: PENDING_RECORDINGS`, `clips: []`, canonical denominator `49` reference words across 4 commands: `2 + 8 + 13 + 26`).
  - No genuine, naturally spoken human recordings exist; all 4 canonical recordings (16 kHz, 16-bit signed PCM, mono, RIFF/WAVE) from one consistent consenting speaker using a physical microphone and all 12 provenance fields per clip are required.
- **Supplementary & Smoke Test Datasets (Non-Qualifying for `GATE-VOICE-02`)**:
  - `synthetic_smoke` (4 Windows SAPI TTS clips): used for `GATE-VOICE-01` latency and CI smoke regression only.
  - `real_speech` (5 JFK 1961 speech slices + `vosk_digits.wav`, `75` total reference words): informational telemetry only.

### 7.4 Benchmark Results (2026-12-07 Run, 10 Warm Iterations per Sample, `n_threads = 4`)

| Sample | Type | Duration | E2E P50 | Native P50 | E2E P90/P95/Max | E2E RTF | Native RTF | WER | CER |
|---|---|---|---|---|---|---|---|---|---|
| `audio_cmd_dictation_10s.wav` | `synthetic_smoke` | `11.025s` | `1.3789s` | `1.3340s` | `1.6702s` | `0.1251` | `0.1210` | `0.0%` | `0.0%` |
| `audio_cmd_query_3s.wav` | `synthetic_smoke` | `3.405s` | `1.0137s` | `1.0043s` | `1.0497s` | `0.2977` | `0.2950` | `0.0%` | `0.0%` |
| `audio_cmd_short_1s.wav` | `synthetic_smoke` | `1.775s` | `0.9776s` | `0.9727s` | `1.0362s` | `0.5508` | `0.5480` | `0.0%` | `0.0%` |
| `audio_cmd_workflow_5s.wav` | `synthetic_smoke` | `4.92s` | `1.0564s` | `1.0413s` | `1.1042s` | **`0.2147`** | `0.2117` | `0.0%` | `0.0%` |
| `jfk.wav` | `real_speech` | `11.0s` | `1.1184s` | `1.0825s` | `1.1795s` | `0.1017` | `0.0984` | `0.0%` | `0.0%` |
| `jfk_dictation_10s.wav` | `real_speech` | `10.0s` | `1.1267s` | `1.0886s` | `1.2637s` | `0.1127` | `0.1089` | `0.0%` | `0.0%` |
| `jfk_query_3s.wav` | `real_speech` | `3.2s` | `1.0208s` | `1.0120s` | `1.0558s` | `0.3190` | `0.3162` | `0.0%` | `0.0%` |
| `jfk_short_1s.wav` | `real_speech` | `1.5s` | `0.9682s` | `0.9639s` | `0.9984s` | `0.6455` | `0.6426` | `50.0%` | `38.5%` |
| `jfk_workflow_5s.wav` | `real_speech` | `5.1s` | `1.0204s` | `1.0040s` | `1.0510s` | `0.2001` | `0.1969` | `0.0%` | `0.0%` |
| `vosk_digits.wav` | `real_speech` | `8.308s` | `1.0302s` | `1.0064s` | `1.0887s` | `0.1240` | `0.1211` | `0.0%` | `0.0%` |

- **Average E2E RTF (all 10 clips)**: `0.2691`
- **Formal Option B Aggregate WER (`GATE-VOICE-02`)**: `NOT RUN` (denominator `49` words; `0` human recordings supplied)
- **Informational Historical Mixed Real-Speech WER**: `2.67%` (`2` edits / `75` words across 5 JFK slices + `vosk_digits.wav`; Macro WER `8.33%`, Macro CER `6.41%`)
- **Informational Synthetic SAPI Smoke WER**: `0.0%`

### 7.5 Resource Telemetry & Concurrent-Load Preservation

- **Isolated Run (`2026-12-07`, Ollama `qwen3.5:2b` NOT Resident)**:
  - **Initial Available System RAM**: `1,940.71 MiB` (reported with `_mb` key suffix in raw telemetry)
  - **Minimum Available System RAM**: `1,647.20 MiB` across `967` continuous samples (`continuous_ram_telemetry_valid: true`; gate summary string reports `1647.21 MB`)
  - **Final Available System RAM**: `2,006.29 MiB`
  - **Peak Working Set**: `334.76 MiB` (`< 450 MiB`)
  - **Final Working Set / Private Usage**: `328.47 MiB` / `811.17 MiB`
  - **GPU VRAM**: Initial `0 MiB`, Peak `0 MiB`, Final `0 MiB`, Delta `0 MiB` (`1,069` observations)
  - **Ollama Residency Checkpoints**: All 14 checkpoints (`pre_init`, `pre_init_stability_check`, `post_init`, 10 sample checkpoints, `post_final`) reported `NOT_RESIDENT` (`"No models currently resident in Ollama memory"`, digest `null`).
- **Historical Concurrent-Load Failure Preserved (`2026-11-18`)**:
  - Because `qwen3.5:2b` was not resident during the `2026-12-07` run (no-forced-warmup constraint), the isolated RAM measurement (`1,647.20 MiB`) **does not** supersede or clear the `2026-11-18` concurrent-load `GATE-VOICE-05` failure (`863.1 MB <= 1536 MiB` when `qwen3.5:2b` was resident in GPU VRAM).

### 7.6 Stage 2 Qualification Gate Summary (2026-12-07)

| Gate ID | Requirement | Status | Measured Evidence & Rationale |
|---|---|---|---|
| `GATE-VOICE-01` | STT RTF <= `0.30` | **PASS** | `audio_cmd_workflow_5s.wav` (`4.92s`): E2E P50 = `1.0564s` (**RTF = `0.2147`**), Native P50 = `1.0413s` (RTF = `0.2117`). |
| `GATE-VOICE-02` | Option B Aggregate WER <= `12.0%` (`49` words) | **NOT RUN** | Missing all 4 natural human recordings (`status: PENDING_RECORDINGS`, `clips: []`). |
| `GATE-VOICE-03` | TTS Latency (`TTFAC < 500ms`; `RTF_synth <= 0.15`) | **NOT RUN** | Deferred to P11.3 Stage 4 (Piper/sherpa-onnx qualification). |
| `GATE-VOICE-04` | `0 MiB` VRAM delta + Ollama `qwen3.5:2b` digest continuity | **NOT RUN** | CPU isolation showed `0 MiB` VRAM delta (`1,069` polls), but `qwen3.5:2b` was not resident in Ollama (`/api/ps` empty; no forced warmup permitted). |
| `GATE-VOICE-05` | Peak WS < `450 MiB` & Available RAM > `1536 MiB` under concurrent load | **FAIL (Historical Preserved)** | `2026-12-07` isolated run: Peak WS `334.76 MiB`, Min Avail RAM `1,647.20 MiB` (Ollama not resident). Preserved `2026-11-18` concurrent-load run failed at **`863.1 MB <= 1536 MiB`**. |
| `GATE-VOICE-06` | `0` raw-audio disk persistence; mutable capture buffers zeroized | **NOT RUN** | User-mode check found `0` temp audio files; kernel ETW minifilter audit requires administrative elevation. No buffer zeroization result is recorded. |
| `GATE-VOICE-07` | `0` outbound sockets & DNS queries | **NOT RUN** | User-mode check found `0` active sockets; kernel ETW DNS audit requires administrative elevation. |
| `GATE-VOICE-08` | Interim STT packaging budget (< `350 MB` combined voice budget) | **NOT RUN (Interim Compliant)** | Interim STT prototype footprint = `80.92 MiB` / `84.85 MB` decimal (`84,845,619` bytes); full combined STT+TTS gate deferred to Stage 4. |
| `GATE-VOICE-09` | Missing/corrupted artifacts fail closed | **PASS (Prototype)** | All 5 isolated fail-closed probes passed (`missing_model`, `truncated_model_header`, `digest_mismatch`, `corrupted_model`, `missing_runtime`); integrated production adapter checks require Step D. |
| `GATE-VOICE-10` | Permissive licensing (voice subsystem full qualification) | **NOT RUN** | STT components pass MIT review (`whisper.cpp` MIT, OpenAI Whisper weights MIT); overall gate pending Stage 4 TTS licensing review. |

### 7.7 Stage 3 Promotion Decision (2026-12-07)

**RECOMMENDATION: DO NOT PROMOTE TO STAGE 3 (BLOCKED).**

`LocalWhisperSpeechToTextAdapter.is_available()` remains `False` (`pico/perception/audio/adapter.py`). Stage 3 development and activation remain blocked until the operator provides:
1. **Option B Human Command Corpus (`GATE-VOICE-02`)**: All 4 canonical commands recorded by one consistent consenting human speaker on a physical microphone (16 kHz, 16-bit mono PCM WAV) with all 12 provenance fields, evaluated via `voice_bench.py` to verify aggregate WER <= `12.0%`.
2. **Concurrent Resident-LLM Verification (`GATE-VOICE-04` & `GATE-VOICE-05`)**: Re-run the qualification benchmark with `qwen3.5:2b` resident in Ollama VRAM (`/api/ps`) to verify `0 MiB` VRAM delta, digest continuity, Peak Working Set `< 450 MiB`, and Available System RAM `> 1536 MiB` under true simultaneous load.
---

## 8. December 17, 2026 — Software-Side Verification and Synthetic Characterization

> [!IMPORTANT]
> **NON-QUALIFICATION EVIDENCE NOTICE**: All runtime and transcription metrics in this section were collected using synthetic Windows SAPI audio (`Microsoft David Desktop`) or mocked/isolated automated tests. They are supporting engineering evidence only and **do not** satisfy `GATE-VOICE-02`, clear the historical `2026-11-18` `GATE-VOICE-05` failure, or promote `P11.3.3` / `LocalWhisperSpeechToTextAdapter`.

### 8.1 Merged Software Hardening Commits
- **PR #145 (`21da17b289fdd9ef5747655d623af69980854c3c`)**: Hardened `tools/bench/run_step_b_etw_audit.ps1` to generate `tracerpt -summary` (`pico_step_b_summary.txt`) alongside `pico_step_b_events.xml`, enforce `EventsLost = 0` and `BuffersLost = 0` scoped strictly to the `EventTrace` `Header` event, fail closed on malformed/duplicate summary lines, and preserve primary errors plus manual `logman stop pico_step_b_etw -ets` recovery instructions on exceptional cleanup failure.
- **PR #155 (`f6e4287c9ac973da4d7a89bba0c805b0518c5467`)**: Hardened `PicoWhisperEngine.transcribe_wav_bytes()` in `tools/bench/whisper_prototype.py` to wrap `wave.Error`/`EOFError`/`struct.error` into `WhisperRuntimeError` (preserving `__cause__`) and zeroize mutable `bytearray` inputs in an outer `try ... finally` block across all exit paths.

### 8.2 Controlled Ollama Residency Verification (Option 1 RAM Cleanup)
- **Model Load (`POST http://127.0.0.1:11434/api/generate`)**: `HTTP 200` in `39.8s` (`llama-server` started in `37.70s`) with `qwen3.5:2b` (`17/25` layers offloaded to `CUDA0`, pinned `CUDA_Host` buffers `979.66 MiB` allocated, `1` resident model).
- **Residency Evidence (`/api/ps`)**: `digest = 0689d44085e06d165161a8a9a1731344278cfb5aade63a3c3dbdb48ab54b130a`, `size_vram = 1,859,030,873` bytes (`expires_at = 2026-12-17T23:11:26.1433276+05:30`).
- **Two-Minute Read-Only Recheck**: Confirmed identical single resident `qwen3.5:2b`, identical `digest`, and identical `size_vram` (`1,859,030,873` bytes).
- **Gate Verdict**: `GATE-VOICE-04` = **`READY FOR CONCURRENT QUALIFICATION — NOT PASSED`** (requires formal Option B human-corpus concurrent run).

### 8.3 Synthetic STT & Concurrent Characterization (`NON_QUALIFICATION_SYNTHETIC_CHARACTERIZATION`)
Executed via `tools/bench/voice_bench.py` (`ggml-base.en-q8_0.bin`, 4 CPU threads, 3 iterations/clip) against 4 local Windows SAPI (`Microsoft David Desktop`) 16 kHz mono 16-bit PCM WAVs while `qwen3.5:2b` remained resident:

| Synthetic Clip | Ref Words | Edits | Synthetic WER | Synthetic CER | E2E RTF | Reference vs. Emitted Transcript (`SYNTHETIC TEST ONLY`) |
|---|---|---|---|---|---|---|
| `syn_cmd_short_1s.wav` | `2` | `0` | `0.00%` | `0.00%` | `0.5176` | Ref: `"PICO stop."` / Emitted: `"Pico Stop"` |
| `syn_cmd_query_3s.wav` | `8` | `0` | `0.00%` | `0.00%` | `0.2826` | Ref: `"What tasks are currently waiting for my approval?"` / Emitted: `"What tasks are currently waiting for my approval?"` |
| `syn_cmd_workflow_5s.wav` | `13` | `0` | `0.00%` | `0.00%` | `0.2066` | Ref: `"Summarize the latest system logs and create a new draft task for review."` / Emitted: `"Summarize the latest system logs and create a new draft task for review."` |
| `syn_cmd_dictation_10s.wav` | `26` | `0` | `0.00%` | `0.00%` | `0.0962` | Ref: `"We need to verify the database migrations, ensure all foreign key constraints are enabled, and check that the memory service cleans up expired working memories automatically."` / Emitted: `"We need to verify the database migrations, ensure all foreign key constraints are enabled, and check that the memory service cleans up expired working memories automatically."` |

- **Average E2E RTF**: `0.2757`
- **Peak Working Set**: `330.6 MB`
- **Minimum Available System RAM**: `5,184.91 MB` (`148` continuous samples)
- **GPU VRAM Delta**: `0 MiB` (`2,491 MiB` initial, peak, and final across `162` samples)
- **Ollama Digest Continuity**: Pre-bench and post-bench `/api/ps` confirmed identical `digest` (`0689d44085e06d165161a8a9a1731344278cfb5aade63a3c3dbdb48ab54b130a`) and `size_vram` (`1,859,030,873` bytes).

### 8.4 Supporting Automated Verification (`f6e4287c9ac973da4d7a89bba0c805b0518c5467`)
- **`pytest tests/test_perception_audio.py tests/test_option_b_benchmark.py tests/test_voice_qualification_prototype.py tests/test_p11_3_step_b_preflight.py -q`**: `251 passed, 5 skipped`
- **`pytest tests/test_voice_runtime_slice.py -q`** (isolated Alembic-migrated temp SQLite DB): `49 passed`
- **PR #155 CI**: `CodeRabbit` `success`, `Vercel Preview Comments` `success`, `7/7` `push` jobs `success`, `6/7` `pull_request` jobs `success` at merge (`Python 3.13` final check completed prior to merge).
- **Formal Governance**: `P11.3.1 = IMPLEMENTED`, `P11.3.2 = PARTIALLY IMPLEMENTED`, `P11.3.3 = BLOCKED`, `LocalWhisperSpeechToTextAdapter.is_available() == False`, `formal_accuracy_corpus.status == "PENDING_RECORDINGS"`, `clips == []`.
