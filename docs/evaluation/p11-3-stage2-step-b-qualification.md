# PICO — P11.3 Stage 2 Hardware Pre-Qualification Closure Report (Step B)

- **Date:** 2026-12-11
- **Repository:** `https://github.com/Lurkaee/PICO`
- **Source `origin/main` SHA:** `abcd65df2cd2eb5e68cbef7c397b3841fe0679af` (Merge of PR #138)
- **Milestone / Phase:** `P11.3.2` — Stage 2 Hardware Pre-Qualification (Step B)
- **Production Adapter State:** `LocalWhisperSpeechToTextAdapter.is_available() == False` (verified)
- **Overall Step B Verdict:** **BLOCKED / INCOMPLETE — DO NOT PROMOTE TO STEP C / STAGE 3**

---

## 1. Host Environment & Hardware Preflight

- **OS:** Microsoft Windows 11 Home Single Language (`10.0.26300`, Build `26300`)
- **CPU:** `13th Gen Intel(R) Core(TM) i5-13420H`
- **System RAM:** `15.64 GiB` physical memory
- **GPU:** `NVIDIA GeForce RTX 3050 A Laptop GPU` (`4094 MiB` total VRAM, `0 MiB` used, `3892 MiB` free at preflight) + `Intel(R) UHD Graphics`
- **Available Disk (`C:`):** `9,275,686,912` bytes (~`8.64 GiB` free)
- **Administrative Elevation (`IsAdmin`):** `False`
- **Ollama Daemon / Residency (`/api/ps`):** `Unable to connect to the remote server` (`http://127.0.0.1:11434/api/ps`); `qwen3.5:2b` **NOT resident** (no automatic pull or warmup performed)

---

## 2. Step B Gate Status Matrix

| Gate ID | Requirement | Status | Measured Evidence & Blocker |
|---|---|---|---|
| `GATE-VOICE-02` | Option B Aggregate WER <= `12.0%` (`<= 5` edits / `49` reference words) | **NOT RUN** | `docs/evaluation/voice_corpus_manifest.json` has `formal_accuracy_corpus.status = "PENDING_RECORDINGS"` and `clips = []`. Zero human recordings supplied. |
| `GATE-VOICE-04` | Ollama `qwen3.5:2b` GPU co-residency (`0 MiB` VRAM delta + digest continuity) | **NOT RUN** | Ollama daemon offline (`http://127.0.0.1:11434/api/ps` unreachable) and `qwen3.5:2b` not resident (`0 MiB` VRAM used). |
| `GATE-VOICE-05` | Peak WS < `450 MiB` & Available RAM > `1536 MiB` under concurrent load | **FAIL (Historical Preserved)** / New Run **NOT RUN** | `2026-11-18` concurrent-load failure (`Minimum available system RAM: 863.1 MB <= 1536 MiB`) remains preserved. New concurrent run cannot execute without `qwen3.5:2b` resident. |
| `GATE-VOICE-06` | `0` raw-audio bytes persisted on disk; mutable capture/adapter buffers zeroized | **NOT RUN** | `IsAdmin: False` blocks the required elevated kernel ETW minifilter filesystem audit; live Option B run blocked. Supporting unit/harness tests pass. |
| `GATE-VOICE-07` | `0` outbound TCP/UDP attempts & `0` DNS queries across process tree | **NOT RUN** | `IsAdmin: False` blocks the required elevated kernel ETW DNS-Client and network audit. |

---

## 3. GATE-VOICE-02 — Option B Human Recording Checklist

When ready to execute `GATE-VOICE-02`, record **four** genuine, naturally spoken human clips with a physical microphone by **one consistent consenting speaker** in **RIFF/WAVE, 16,000 Hz, 16-bit signed PCM (little-endian), mono**:

1. `cmd_short_1s`: `"PICO stop."` (2 words)
2. `cmd_query_3s`: `"What tasks are currently waiting for my approval?"` (8 words)
3. `cmd_workflow_5s`: `"Summarize the latest system logs and create a new draft task for review."` (13 words)
4. `cmd_dictation_10s`: `"We need to verify the database migrations, ensure all foreign key constraints are enabled, and check that the memory service cleans up expired working memories automatically."` (26 words)

Total canonical denominator: **49 reference words** (`WER = total_edits / 49`, PASS `<= 5` edits, FAIL `>= 6` edits).

For each clip, populate `formal_accuracy_corpus.clips[]` in a local/staged manifest (never commit raw human `.wav` files to Git) with all 12 required provenance fields:
`command_id`, `filename`, `sha256_digest`, `size_bytes`, `sample_rate_hz`, `channels`, `sample_format`, `duration_seconds`, `consenting_speaker_id` (pseudonymous), `physical_microphone_model`, `acoustic_environment_description`, `ground_truth_transcript`.

Run with:
```powershell
python tools/bench/voice_bench.py --option-b-corpus-dir <LOCAL_CORPUS_DIR>
```

---

## 4. Owner-Run Elevated Audit Commands (GATE-VOICE-06 & GATE-VOICE-07)

Because this qualification shell ran without administrative privileges (`IsAdmin: False`), the owner must execute the elevated ETW audits from an **Administrator PowerShell** while running the concurrent benchmark:

```powershell
# Start elevated kernel File I/O + DNS-Client ETW trace
logman create trace pico_step_b_etw -ow -o C:\Temp\pico_step_b.etl -p "Microsoft-Windows-Kernel-File" 0x10 -nb 16 16 -bs 1024 -ets
logman update trace pico_step_b_etw -p "Microsoft-Windows-DNS-Client" 0xffffffffffffffff -ets
logman update trace pico_step_b_etw -p "Microsoft-Windows-TCPIP" 0xffffffffffffffff -ets

# Run Option B benchmark with qwen3.5:2b resident in Ollama
python tools/bench/voice_bench.py --option-b-corpus-dir <LOCAL_CORPUS_DIR>

# Stop ETW trace and inspect events for the benchmark PID tree
logman stop pico_step_b_etw -ets
tracerpt C:\Temp\pico_step_b.etl -o C:\Temp\pico_step_b_events.xml -of XML
```

---

## 5. Supporting Automated Qualification Tests Executed

- **Initial Unmigrated Standalone Run (Preserved):**
  - `..\PICO\.venv\Scripts\python.exe -m pytest tests/test_voice_runtime_slice.py -q` (without prior `apply_pending_migrations()` in the fresh worktree):
    - **34 passed, 15 failed** (`sqlite3.OperationalError: no such table: conversations` on tests using global `SessionLocal` directly).
- **Root-Cause Verification & Corrected Isolated Disposable-DB Runs:**
  - Confirmed `pico/core/config.py` (`DATABASE_URL`), `pico/db/session.py` (`SessionLocal` + `apply_pending_migrations()`), and `pico/main.py` (`lifespan` startup migration). Setting `DATABASE_URL` to a unique temporary SQLite file outside the repository, running `apply_pending_migrations()`, and cleaning up the `.db`/`.db-wal`/`.db-shm`/lock files afterward resolved all 15 failures:
  - `..\PICO\.venv\Scripts\python.exe -m pytest tests/test_voice_runtime_slice.py -q` (with `apply_pending_migrations()` on disposable `DATABASE_URL`):
    - **49 passed** (`1.15s`).
  - `..\PICO\.venv\Scripts\python.exe -m pytest tests/test_option_b_benchmark.py tests/test_voice_qualification_prototype.py tests/test_perception_audio.py tests/test_p11_5_desktop_perception.py tests/test_voice_runtime_slice.py -q` (with `apply_pending_migrations()` on disposable `DATABASE_URL`):
    - **284 passed, 4 skipped** (`33.33s`; the 4 skipped tests require Windows symlink/hardlink elevation/developer mode).

---

## 6. Historical Failures Preserved

- **2026-11-18 `GATE-VOICE-05` Concurrent-Load Failure:** `Minimum available system RAM: 863.1 MB <= 1536 MiB` (while `qwen3.5:2b` was GPU-resident). Preserved in `docs/evaluation/voice-qualification-results.md`.

---

## 7. Remaining Owner Actions Required for Step B Closure

1. Record the 4 Option B human command WAVs using a physical microphone and store them locally outside Git.
2. Start Ollama locally and verify `qwen3.5:2b` is resident in `/api/ps`.
3. From an **elevated (Administrator)** shell, run `voice_bench.py --option-b-corpus-dir <LOCAL_CORPUS_DIR>` with ETW File/DNS/TCPIP tracing enabled to collect `GATE-VOICE-02`, `04`, `05`, `06`, and `07` evidence simultaneously.
4. Keep `LocalWhisperSpeechToTextAdapter.is_available() == False` and P11.3.2 `PARTIALLY IMPLEMENTED` / P11.3.3 `BLOCKED` until all five Step B gates pass.
