# PICO — P11.3 Step B Owner-Run Qualification Guide

This guide explains how the project owner executes the remaining physical hardware pre-qualification gates (**Step B**: `GATE-VOICE-02`, `GATE-VOICE-04`, `GATE-VOICE-05`, `GATE-VOICE-06`, `GATE-VOICE-07`) on the target Windows host without modifying production defaults (`LocalWhisperSpeechToTextAdapter.is_available() == False`).

---

## 1. Record the Four Canonical Option B Commands (`GATE-VOICE-02`)

Record **four** genuine, naturally spoken human clips using a physical microphone in a standard room environment by **one consistent consenting speaker** (pseudonymous `consenting_speaker_id`).

- **Required Format:** RIFF/WAVE, `16,000 Hz`, `16-bit signed PCM (little-endian)`, `1` channel (mono), uncompressed (`fmt ` PCM tag `1`).
- **Canonical Commands (49 total reference words):**
  1. `cmd_short_1s` (2 words): `"PICO stop."`
  2. `cmd_query_3s` (8 words): `"What tasks are currently waiting for my approval?"`
  3. `cmd_workflow_5s` (13 words): `"Summarize the latest system logs and create a new draft task for review."`
  4. `cmd_dictation_10s` (26 words): `"We need to verify the database migrations, ensure all foreign key constraints are enabled, and check that the memory service cleans up expired working memories automatically."`

Store the `.wav` files in a **local-only directory outside Git** (e.g., `C:\Users\<USER>\pico-local-corpus\option-b\`). **Never commit raw human audio recordings to Git.**

---

## 2. Validate Corpus Provenance & Local Manifest

Create a local staged manifest (`<LOCAL_MANIFEST_JSON>`, kept outside Git) copied from `docs/evaluation/voice_corpus_manifest.json` with `formal_accuracy_corpus.status` set to `"RECORDED"` and all 12 required fields populated per clip:
`command_id`, `filename`, `sha256_digest`, `size_bytes`, `sample_rate_hz`, `channels`, `sample_format`, `duration_seconds`, `consenting_speaker_id`, `physical_microphone_model`, `acoustic_environment_description`, `ground_truth_transcript`.

---

## 3. Start Ollama Manually & Confirm Single-Model `qwen3.5:2b` Residency (`GATE-VOICE-04`)

1. Check whether Ollama is already running and whether any other models (such as an embedding model) are currently resident:
   ```powershell
   Invoke-RestMethod http://127.0.0.1:11434/api/ps | ConvertTo-Json -Depth 4
   ```
   If the daemon is unreachable, start `ollama serve` in a terminal with an explicit keep-alive (`$env:OLLAMA_KEEP_ALIVE = "30m"`; Ollama defaults to unloading idle models after 5 minutes).
   If any other model is resident, unload it first (`ollama stop <other_model>`) to preserve single-model residency.
2. Check whether the `qwen3.5:2b` artifact is already installed locally:
   ```powershell
   ollama list
   ```
3. **If `qwen3.5:2b` is missing, stop and obtain explicit owner authorization before downloading.** Do not pull models automatically.
4. If `qwen3.5:2b` is already installed, open a **separate foreground terminal**, set keep-alive long enough for the benchmark, and run:
   ```powershell
   $env:OLLAMA_KEEP_ALIVE = "30m"
   ollama run qwen3.5:2b
   ```
5. **Keep that interactive session alive** during the qualification benchmark, then unload the model afterward (`ollama stop qwen3.5:2b`).
6. Confirm genuine single-model GPU residency (`qwen3.5:2b` only, `size_vram > 0`, and non-empty `digest`) via `/api/ps`:
   ```powershell
   Invoke-RestMethod http://127.0.0.1:11434/api/ps | ConvertTo-Json -Depth 4
   ```

---

## 4. Verify Benchmark Runtime Artifacts & Run Read-Only Preflight

In addition to `<LOCAL_CORPUS_DIR>`, `tools/bench/voice_bench.py` requires the staged Whisper artifacts and baseline corpus (`--model` `ggml-base.en-q8_0.bin`, `--runtime-dir` containing `pico_whisper_shim.dll` and `whisper.dll` in `%LOCALAPPDATA%\PICO\runtime\bin` by default, and `--corpus-dir` containing baseline WAVs in `%LOCALAPPDATA%\PICO\corpus` by default; see `tools/packaging/stage_windows_bundle.py`). If `--corpus-dir` is empty, `voice_bench.py` exits before writing reports.

Run the read-only preflight check, passing your local manifest and corpus directory explicitly:

```powershell
python tools/bench/p11_3_step_b_preflight.py `
  --manifest <LOCAL_MANIFEST_JSON> `
  --option-b-corpus-dir <LOCAL_CORPUS_DIR> `
  --output-dir <LOCAL_OUTPUT_DIR>
```

Verify `GATE-VOICE-02`, `GATE-VOICE-04`, and `GATE-VOICE-05` report `READY_TO_RUN`, and confirm the ETW providers (`Microsoft-Windows-Kernel-File`, `Microsoft-Windows-DNS-Client`, `Microsoft-Windows-TCPIP`) are detected.

---

## 5. Open Administrator PowerShell & Run Concurrent Benchmark + ETW Audits

Right-click **PowerShell** -> **Run as Administrator**, navigate to your PICO checkout, and run the validated ETW trace alongside `voice_bench.py` using the canonical audit directory `C:\Temp\pico-step-b-audit` (checking `$LASTEXITCODE` after every native command so incomplete traces are rejected immediately):

```powershell
$ErrorActionPreference = "Stop"

# 1. Ensure the canonical local audit directory exists outside Git
New-Item -ItemType Directory -Path C:\Temp\pico-step-b-audit -Force | Out-Null

# 2. Start ETW traces using verified Windows providers:
#    - Microsoft-Windows-Kernel-File {EDD08927-9CC4-4E65-B970-C2560FB5C289} (0x1290 = FILENAME | CREATE | WRITE | CREATE_NEW_FILE)
#    - Microsoft-Windows-DNS-Client  {1C95126E-7EEA-49A9-A3FE-A378B03DDB4D}
#    - Microsoft-Windows-TCPIP       {2F07E2EE-15DB-40F1-90EF-9D7BA282188A}
logman create trace pico_step_b_etw -ow -o C:\Temp\pico-step-b-audit\pico_step_b.etl -p "Microsoft-Windows-Kernel-File" 0x1290 -nb 16 16 -bs 1024 -ets
if ($LASTEXITCODE -ne 0) { throw "Failed creating ETW trace (exit $LASTEXITCODE)" }
logman update trace pico_step_b_etw -p "Microsoft-Windows-DNS-Client" 0xffffffffffffffff -ets
if ($LASTEXITCODE -ne 0) { logman stop pico_step_b_etw -ets; throw "Failed enabling DNS-Client ETW provider (exit $LASTEXITCODE)" }
logman update trace pico_step_b_etw -p "Microsoft-Windows-TCPIP" 0xffffffffffffffff -ets
if ($LASTEXITCODE -ne 0) { logman stop pico_step_b_etw -ets; throw "Failed enabling TCPIP ETW provider (exit $LASTEXITCODE)" }

# 3. Execute the Option B + concurrent hardware benchmark with explicit local paths
python tools/bench/voice_bench.py `
  --manifest-path <LOCAL_MANIFEST_JSON> `
  --option-b-corpus-dir <LOCAL_CORPUS_DIR> `
  --output-json <LOCAL_OUTPUT_DIR>\voice_bench_results.json `
  --output-md <LOCAL_OUTPUT_DIR>\voice_bench_results.md
if ($LASTEXITCODE -ne 0) { logman stop pico_step_b_etw -ets; throw "voice_bench.py failed (exit $LASTEXITCODE)" }

# 4. Stop ETW trace and export XML for inspection
logman stop pico_step_b_etw -ets
if ($LASTEXITCODE -ne 0) { throw "Failed stopping ETW trace (exit $LASTEXITCODE)" }
tracerpt C:\Temp\pico-step-b-audit\pico_step_b.etl -o C:\Temp\pico-step-b-audit\pico_step_b_events.xml -of XML
if ($LASTEXITCODE -ne 0) { throw "tracerpt export failed (exit $LASTEXITCODE)" }
```

*(Keep benchmark outputs in `<LOCAL_OUTPUT_DIR>` outside the Git repository by default. Verify `GATE-VOICE-05` thresholds: Peak Working Set `< 450 MiB` and Minimum Available System RAM `> 1536 MiB`, preserving the historical `2026-11-18` `863.1 MB` failure in the ledger.)*

---

## 6. Collect Evidence & Keep Private Artifacts Out of Git

- Inspect `C:\Temp\pico-step-b-audit\pico_step_b_events.xml` for the benchmark/Whisper PID tree:
  - **`GATE-VOICE-06`**: Confirm **0** new raw-audio disk writes by the benchmark or Whisper runtime.
  - **`GATE-VOICE-07`**: Loopback HTTP polling from `voice_bench.py` to `127.0.0.1:11434` (`/api/ps` residency checks) is expected and permitted; confirm **0** non-loopback/external TCP or UDP connection attempts and **0** DNS queries across the benchmark and Whisper process tree.
- After reviewing `<LOCAL_OUTPUT_DIR>\voice_bench_results.md`, copy only sanitized qualification results, timestamps, digests, and gate outcomes into `docs/evaluation/voice-qualification-results.md` and `docs/evaluation/p11-3-stage2-step-b-qualification.md`.
- **Never commit** `.wav` recordings, local manifests containing personal info, `.etl` trace files, raw `.xml` event dumps, real speaker names, or machine-specific local paths to Git.
