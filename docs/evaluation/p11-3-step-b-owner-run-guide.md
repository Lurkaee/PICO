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

Ollama defaults to unloading idle models after 5 minutes, and setting `$env:OLLAMA_KEEP_ALIVE` in a client shell does **not** alter an already-running daemon's environment. Follow the case matching your host:

1. Check whether Ollama is already running and whether any other models (such as an embedding model) are currently resident:
   ```powershell
   Invoke-RestMethod http://127.0.0.1:11434/api/ps | ConvertTo-Json -Depth 4
   ```
   - **If any other model is resident**, unload it first (`ollama stop <other_model>`) to preserve single-model residency.
2. Start or configure the daemon **before** running `ollama list` (on Windows, `ollama list` can auto-start the desktop daemon):
   - **Case A — Daemon NOT running:** Set `$env:OLLAMA_KEEP_ALIVE = "30m"` in the **server terminal** and run `ollama serve` first.
   - **Case B — Daemon ALREADY running (or auto-started):** Keep it running and use the API `keep_alive` parameter in Step 4 below.
3. Check whether `qwen3.5:2b` is already installed locally:
   ```powershell
   ollama list
   ```
   - **If `qwen3.5:2b` is missing, stop and obtain explicit owner authorization before downloading.** Do not pull models automatically.
4. Load `qwen3.5:2b` with explicit keep-alive:
   - In **Case B** (or if `ollama list` auto-started the daemon), preload/pin the already-installed `qwen3.5:2b` via Ollama's documented `/api/generate` `keep_alive` parameter (or `ollama run qwen3.5:2b --keepalive 30m` in a separate foreground terminal):
     ```powershell
     Invoke-RestMethod -Method Post -Uri http://127.0.0.1:11434/api/generate -ContentType "application/json" -Body '{"model":"qwen3.5:2b","prompt":"","keep_alive":"30m"}'
     ```
5. Confirm genuine single-model GPU residency (`qwen3.5:2b` only, `size_vram > 0`, and non-empty `digest`) via `/api/ps`:
   ```powershell
   Invoke-RestMethod http://127.0.0.1:11434/api/ps | ConvertTo-Json -Depth 4
   ```
6. After the qualification benchmark finishes, unload the model (`ollama stop qwen3.5:2b`).

---

## 4. Verify Whisper Shim Prerequisites & Run Read-Only Preflight

Before running `tools/bench/voice_bench.py`, confirm all three local runtime/corpus prerequisites are staged (missing any of these is a **blocker**—`voice_bench.py` will fail or exit before writing reports):

- **Whisper Native Shim & DLLs (`--runtime-dir`)**: Built and staged into `%LOCALAPPDATA%\PICO\runtime\bin\` (`ggml-base.dll`, `ggml-cpu.dll`, `ggml.dll`, `whisper.dll`, `pico_whisper_shim.dll`) following [tools/whisper_shim/README.md](../../tools/whisper_shim/README.md) (`.\tools\whisper_shim\build_shim.ps1`).
- **Whisper Model Weights (`--model`)**: `%LOCALAPPDATA%\PICO\models\whisper\ggml-base.en-q8_0.bin`.
- **Baseline Qualification WAV Corpus (`--corpus-dir`)**: `%LOCALAPPDATA%\PICO\corpus` (must remain **separate** from your Option B human speech directory `--option-b-corpus-dir`).

Run the read-only preflight check, passing your local manifest and Option B corpus directory explicitly:

```powershell
python tools/bench/p11_3_step_b_preflight.py `
  --manifest <LOCAL_MANIFEST_JSON> `
  --option-b-corpus-dir <LOCAL_CORPUS_DIR> `
  --output-dir <LOCAL_OUTPUT_DIR>
```

Verify `GATE-VOICE-02`, `GATE-VOICE-04`, and `GATE-VOICE-05` report `READY_TO_RUN`, and confirm the ETW providers (`Microsoft-Windows-Kernel-File`, `Microsoft-Windows-DNS-Client`, `Microsoft-Windows-TCPIP`) are detected.

---

## 5. Open Administrator PowerShell & Run Atomic ETW + Benchmark Script

Right-click **PowerShell** -> **Run as Administrator**, navigate to your PICO checkout, and invoke the atomic audit script `tools/bench/run_step_b_etw_audit.ps1`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools/bench/run_step_b_etw_audit.ps1 `
  -ManifestPath <LOCAL_MANIFEST_JSON> `
  -OptionBCorpusDir <LOCAL_CORPUS_DIR> `
  -OutputDir <LOCAL_OUTPUT_DIR>
```

`run_step_b_etw_audit.ps1` creates a fresh, uniquely named subdirectory under `C:\Temp\pico-step-b-audit\run_<timestamp>_<id>`, enables `Microsoft-Windows-Kernel-File` (`0x1290`), `Microsoft-Windows-DNS-Client`, and `Microsoft-Windows-TCPIP`, executes `voice_bench.py`, stops the trace safely on any error (reporting both the primary failure and `logman stop pico_step_b_etw -ets` recovery instructions if cleanup stop also fails), and exports both `pico_step_b_events.xml` and `pico_step_b_summary.txt` (via `tracerpt ... -of XML -summary`) **only** when every preceding step succeeds. Because Windows `tracerpt -summary` reports `Total Events  Lost` (`EventsLost`) but does not reliably emit `Buffers Lost`, the `EventTrace` `Header` event in `pico_step_b_events.xml` is the required authority for `BuffersLost` (and the second independent source for `EventsLost`); before printing `AUDIT_COMPLETE`, the script validates both sources and fails closed if either counter is nonzero, missing, malformed, ambiguous (duplicate), or inconsistent.

*(Do **not** inspect or accept zero-event evidence if provider setup, `voice_bench.py`, `logman stop`, `tracerpt`, or trace-integrity validation fails. If `logman stop` fails, run `logman stop pico_step_b_etw -ets` to clean up any lingering session, discard the incomplete `run_<timestamp>_<id>` directory, and re-run the script. Keep benchmark outputs in `<LOCAL_OUTPUT_DIR>` outside Git. Verify `GATE-VOICE-05` thresholds: Peak Working Set `< 450 MiB` and Minimum Available System RAM `> 1536 MiB`, preserving the historical `2026-11-18` `863.1 MB` failure.)*

---

## 6. Collect Evidence & Keep Private Artifacts Out of Git

- Inspect `pico_step_b_summary.txt` and `pico_step_b_events.xml` under `C:\Temp\pico-step-b-audit\run_<timestamp>_<id>\` for the benchmark/Whisper PID tree:
  - **Trace Integrity**: `run_step_b_etw_audit.ps1` enforces `Events Lost = 0` and `Buffers Lost = 0` automatically before emitting `EVENTS_LOST: 0`, `BUFFERS_LOST: 0`, `SUMMARY_PATH`, and `AUDIT_COMPLETE`. You can also verify independently by reading `pico_step_b_summary.txt` (`Total Events  Lost      0`) and checking `<Data Name="EventsLost">0</Data>` and `<Data Name="BuffersLost">0</Data>` in the `EventTrace` header of `pico_step_b_events.xml`. Missing, malformed, or nonzero counters invalidate the trace because dropped events/buffers can hide unauthorized disk writes or network egress; discard the incomplete run directory and re-run.
  - **`GATE-VOICE-06`**: Confirm **0** new raw-audio disk writes by the benchmark or Whisper runtime.
  - **`GATE-VOICE-07`**: Loopback HTTP polling from `voice_bench.py` to `127.0.0.1:11434` (`/api/ps` residency checks) is expected and permitted; confirm **0** non-loopback/external TCP or UDP connection attempts and **0** DNS queries across the benchmark and Whisper process tree.
- After reviewing `<LOCAL_OUTPUT_DIR>\voice_bench_results.md`, copy only sanitized qualification results, timestamps, digests, and gate outcomes into `docs/evaluation/voice-qualification-results.md` and `docs/evaluation/p11-3-stage2-step-b-qualification.md`.
- **Never commit** `.wav` recordings, local manifests containing personal info, `.etl` trace files, raw `.xml` event dumps, real speaker names, or machine-specific local paths to Git.
