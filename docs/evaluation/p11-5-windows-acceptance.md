# P11.5 Packaged Windows Interactive Acceptance Report

- **Date:** 2026-12-11
- **Repository:** `https://github.com/Lurkaee/PICO`
- **Target `origin/main` SHA:** `aaa02b83e5fbabbf06ec7c6283f0e55f50ec6464` (Merge of PR #137)
- **P11.5 Merged PRs:**
  - PR #125 (`feature/p11-5-desktop-perception`, merged `2026-12-07T18:19:22Z`, head `07983209b475ec3c5c7f59a6f376964d9a0724b6`)
  - PR #127 (`feature/p11-5-desktop-perception-followup`, merged `2026-12-11T16:23:03Z`, merge commit `0b00e8ff5649ce2e717c19fa434841980e0d736d`)
- **Frontend Recovery Merged PR:** PR #137 (`recovery/pico-frontend-redesign`, merged `2026-12-11T17:26:06Z`, merge commit `aaa02b83e5fbabbf06ec7c6283f0e55f50ec6464`)
- **Application Version (`frontend/src-tauri/tauri.conf.json`):** `0.1.0`
- **Final Verdict:** `INCOMPLETE` — **`NOT RUN — INTERACTIVE WINDOWS SESSION UNAVAILABLE`**

---

## 1. Environment & Preflight Evidence

### Host Hardware & OS
- **OS:** Microsoft Windows 11 Home Single Language (`10.0.26300`, Build `26300`)
- **CPU:** 13th Gen Intel(R) Core(TM) i5-13420H
- **System RAM:** 15.64 GiB reported physical memory
- **GPU:** NVIDIA GeForce RTX 3050 A Laptop GPU / Intel(R) UHD Graphics
- **Local Ollama Binary:** Present (`ollama.exe`), `ollama list` returned no active daemon response during preflight (exit code 1)
- **Local NSIS Toolchain (`makensis`):** Not installed in PATH in this environment

### Interactive Desktop Probe
The qualification shell executed inside an isolated sandboxed desktop:
- `WindowStation`: `WinSta0`
- `ThreadDesktop`: `exebox-PLC546KS6TZWZEVCTCCGCCVCVK`
- `OpenInputDesktop(0, False, 1)`: `436`
- `ctypes.windll.user32.GetForegroundWindow()`: `0`

Because `GetForegroundWindow()` returns `0` in this sandboxed `exebox-*` desktop and no interactive human desktop/tray UI session is attached, live Win32 foreground window capture, native companion `ObservingDesktop` window painting, and tray menu interaction cannot be executed truthfully.

### Post-Merge CI Verification (`aaa02b83e5fbabbf06ec7c6283f0e55f50ec6464`)
GitHub Actions Run [`48836211130`](https://github.com/Lurkaee/PICO/actions/runs/48836211130) completed **7/7** jobs with `success`:
- `Python 3.12 on windows-latest`: `completed` (`success`)
- `Python 3.13 on windows-latest`: `completed` (`success`)
- `Python 3.14 on windows-latest`: `completed` (`success`)
- `Frontend (Node 22)`: `completed` (`success`)
- `Desktop Shell (Windows MSVC)`: `completed` (`success`)
- `Native Whisper Shim (Windows MSVC)`: `completed` (`success`)
- `Windows Installer & Qualification (NSIS)`: `completed` (`success`)

*(Per PICO qualification rules, passing CI and automated unit/integration tests are not substitutes for live packaged interactive acceptance.)*

---

## 2. Package Verification
- **NSIS Package Build / Hash:** `NOT RUN — INTERACTIVE WINDOWS SESSION UNAVAILABLE` (canonical CI NSIS job `48836211130` passed for `aaa02b8`, but local interactive NSIS installation and launch were not performed in the non-interactive `exebox-*` session).

---

## 3. Acceptance Scenarios (A–E)

| Scenario | Description | Status | Notes |
|---|---|---|---|
| **A** | Explicit observation, `ObservingDesktop` indicator, WinRT OCR, local `qwen3.5:2b` explanation | `NOT RUN — INTERACTIVE WINDOWS SESSION UNAVAILABLE` | Requires interactive desktop foreground window (`GetForegroundWindow() != 0`), visible native companion HWND, and running `ollama` with `qwen3.5:2b`. |
| **B** | Untrusted screen content & prompt-injection isolation | `NOT RUN — INTERACTIVE WINDOWS SESSION UNAVAILABLE` | Covered in automated unit/API tests only; live packaged E2E pending interactive session. |
| **C** | Tray `Cancel Desktop Observation` & clean subsequent run | `NOT RUN — INTERACTIVE WINDOWS SESSION UNAVAILABLE` | Requires interactive Windows system tray interaction. |
| **D** | Companion close/hide cancellation race | `NOT RUN — INTERACTIVE WINDOWS SESSION UNAVAILABLE` | Requires interactive Windows companion window lifecycle. |
| **E** | Cleanup, buffer zeroization, lease release, and failure paths | `NOT RUN — INTERACTIVE WINDOWS SESSION UNAVAILABLE` | Requires live packaged runtime verification. |

---

## 4. Privacy & Persistence Audit
- **Committed Defaults Preserved:**
  - `DESKTOP_CAPTURE_ENABLED = False`
  - `DESKTOP_FULL_SCREEN_CAPTURE_ENABLED = False`
- **Runtime Persistence Check:** No live capture session ran; no screenshots, raw frames, OCR text, window titles, PIDs, or HWNDs were created or persisted during qualification.

---

## 5. Remaining Blockers & Required Human Actions
1. Download or build the NSIS installer (`PICO_0.1.0_x64-setup.exe`) corresponding to `aaa02b83e5fbabbf06ec7c6283f0e55f50ec6464` (or current `main`).
2. Ensure local Ollama is running with `qwen3.5:2b` resident.
3. Install and launch the packaged app inside an unlocked, genuinely interactive Windows 11 desktop session.
4. Temporarily enable desktop capture strictly for the manual QA session (`DESKTOP_CAPTURE_ENABLED=True`, keeping `DESKTOP_FULL_SCREEN_CAPTURE_ENABLED=False`), execute Scenarios A–E with a synthetic Notepad window, inspect SQLite/logs for zero raw-frame/OCR persistence, and revert the temporary setting afterward.
5. Preserve P11.5 as `PARTIALLY IMPLEMENTED` until all scenarios A–E pass with recorded evidence.
