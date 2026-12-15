"""Read-only P11.3 Step B hardware qualification readiness preflight utility.

Inspects local readiness for the five mandatory Step B gates:
- GATE-VOICE-02: Option B human speech corpus readiness
- GATE-VOICE-04: Ollama local model (qwen3.5:2b) GPU co-residency
- GATE-VOICE-05: Concurrent RAM baseline & resident-LLM prerequisite
- GATE-VOICE-06: Disk retention & buffer-zeroization ETW audit readiness
- GATE-VOICE-07: Network & DNS isolation ETW audit readiness

Strictly read-only by default:
- Never starts Ollama, pulls/loads/warms up models, or calls cloud APIs.
- Never records audio, invokes Whisper inference, or starts ETW traces.
- Never modifies system/firewall/privacy settings or writes into the repository.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.bench import option_b_eval, voice_bench

DEFAULT_MANIFEST_PATH = REPO_ROOT / "docs" / "evaluation" / "voice_corpus_manifest.json"
DEFAULT_EXPECTED_MODEL = "qwen3.5:2b"
HISTORICAL_RAM_FAILURE = (
    "2026-11-18 GATE-VOICE-05 FAIL preserved: Minimum available system RAM 863.1 MB <= 1536 MiB "
    "under concurrent load with qwen3.5:2b resident."
)
ETW_PROVIDERS_REQUIRED = (
    "Microsoft-Windows-Kernel-File",
    "Microsoft-Windows-DNS-Client",
    "Microsoft-Windows-TCPIP",
)


class ReadinessState(str, Enum):
    """Readiness status for a Step B gate (not a qualification PASS/FAIL verdict)."""

    READY_TO_RUN = "READY_TO_RUN"
    BLOCKED = "BLOCKED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


def is_process_elevated() -> bool:
    """Return True if the current process has Windows Administrator privileges."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def query_gpu_telemetry() -> dict[str, Any]:
    """Query GPU name and VRAM metrics via nvidia-smi without modifying GPU state."""
    nvsmi = shutil.which("nvidia-smi")
    if not nvsmi:
        return {
            "available": False,
            "error": "nvidia-smi not found on PATH",
            "gpus": [],
        }
    try:
        proc = subprocess.run(
            [
                nvsmi,
                "--query-gpu=name,memory.total,memory.used,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return {
                "available": False,
                "error": f"nvidia-smi exited with code {proc.returncode}",
                "gpus": [],
            }
        gpus: list[dict[str, Any]] = []
        for line in proc.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 4:
                gpus.append(
                    {
                        "name": parts[0],
                        "vram_total_mib": int(float(parts[1])),
                        "vram_used_mib": int(float(parts[2])),
                        "vram_free_mib": int(float(parts[3])),
                    }
                )
        return {
            "available": len(gpus) > 0,
            "error": None if gpus else "No GPUs reported by nvidia-smi",
            "gpus": gpus,
        }
    except Exception as exc:
        return {
            "available": False,
            "error": f"nvidia-smi query failed: {type(exc).__name__}",
            "gpus": [],
        }


def query_top_memory_consumers(limit: int = 5) -> list[dict[str, Any]]:
    """Collect a read-only snapshot of top process memory consumers on Windows."""
    if os.name != "nt":
        return []
    tasklist = shutil.which("tasklist")
    if not tasklist:
        return []
    try:
        proc = subprocess.run(
            [tasklist, "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return []
        entries: list[dict[str, Any]] = []
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            cols = [c.strip('"') for c in line.split('","')]
            if len(cols) < 5:
                continue
            name, pid_str, _, _, mem_str = cols[:5]
            digits = "".join(ch for ch in mem_str if ch.isdigit())
            if not digits:
                continue
            mem_kib = int(digits)
            entries.append(
                {
                    "process_name": name,
                    "pid": int(pid_str) if pid_str.isdigit() else None,
                    "working_set_mib": round(mem_kib / 1024.0, 2),
                }
            )
        entries.sort(key=lambda item: item["working_set_mib"], reverse=True)
        return entries[:limit]
    except Exception:
        return []


def check_etw_provider_available(provider_name: str) -> tuple[bool, str | None]:
    """Check whether a Windows ETW provider is registered using logman."""
    logman = shutil.which("logman")
    if not logman:
        return False, "logman.exe not found on PATH"
    try:
        proc = subprocess.run(
            [logman, "query", "providers", provider_name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and provider_name.lower() in proc.stdout.lower():
            return True, None
        return False, f"ETW provider '{provider_name}' not found (exit {proc.returncode})"
    except Exception as exc:
        return False, f"ETW provider query failed for '{provider_name}': {type(exc).__name__}"


def _build_owner_etw_commands() -> list[str]:
    """Return the validated Administrator PowerShell ETW + benchmark commands."""
    return [
        "New-Item -ItemType Directory -Path C:\\Temp\\pico-step-b-audit -Force | Out-Null",
        'logman create trace pico_step_b_etw -ow -o C:\\Temp\\pico-step-b-audit\\pico_step_b.etl -p "Microsoft-Windows-Kernel-File" 0x1290 -nb 16 16 -bs 1024 -ets',
        'logman update trace pico_step_b_etw -p "Microsoft-Windows-DNS-Client" 0xffffffffffffffff -ets',
        'logman update trace pico_step_b_etw -p "Microsoft-Windows-TCPIP" 0xffffffffffffffff -ets',
        (
            "python tools/bench/voice_bench.py "
            "--manifest-path <LOCAL_MANIFEST_JSON> "
            "--option-b-corpus-dir <LOCAL_CORPUS_DIR> "
            "--output-json <LOCAL_OUTPUT_DIR>\\voice_bench_results.json "
            "--output-md <LOCAL_OUTPUT_DIR>\\voice_bench_results.md"
        ),
        "logman stop pico_step_b_etw -ets",
        "tracerpt C:\\Temp\\pico-step-b-audit\\pico_step_b.etl -o C:\\Temp\\pico-step-b-audit\\pico_step_b_events.xml -of XML",
    ]


def check_gate_voice_02(
    manifest_path: Path,
    corpus_dir: Path | None,
) -> dict[str, Any]:
    """Evaluate GATE-VOICE-02 Option B corpus readiness without modifying files."""
    blockers: list[str] = []
    manifest_display = manifest_path.name
    try:
        manifest_bytes = manifest_path.read_bytes()
    except FileNotFoundError:
        return {
            "gate": "GATE-VOICE-02",
            "readiness": ReadinessState.BLOCKED.value,
            "manifest_name": manifest_display,
            "manifest_sha256": None,
            "manifest_status": None,
            "canonical_word_count": None,
            "registered_clips": 0,
            "validated_clips": [],
            "speaker_id": None,
            "blockers": [f"Manifest file not found: {manifest_display}"],
            "owner_actions": ["Restore or supply a valid Option B corpus manifest JSON."],
        }
    except OSError as exc:
        return {
            "gate": "GATE-VOICE-02",
            "readiness": ReadinessState.INSUFFICIENT_EVIDENCE.value,
            "manifest_name": manifest_display,
            "manifest_sha256": None,
            "manifest_status": None,
            "canonical_word_count": None,
            "registered_clips": 0,
            "validated_clips": [],
            "speaker_id": None,
            "blockers": [f"Failed to read manifest ({type(exc).__name__})."],
            "owner_actions": ["Verify manifest file permissions and readability."],
        }

    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    try:
        manifest_data = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {
            "gate": "GATE-VOICE-02",
            "readiness": ReadinessState.BLOCKED.value,
            "manifest_name": manifest_display,
            "manifest_sha256": manifest_sha256,
            "manifest_status": None,
            "canonical_word_count": None,
            "registered_clips": 0,
            "validated_clips": [],
            "speaker_id": None,
            "blockers": [f"Manifest JSON parse error: {type(exc).__name__}"],
            "owner_actions": ["Fix JSON syntax errors in the Option B manifest."],
        }

    raw_corpus_section = manifest_data.get("formal_accuracy_corpus") if isinstance(manifest_data, dict) else None
    manifest_status = (
        raw_corpus_section.get("status")
        if isinstance(raw_corpus_section, dict)
        else None
    )

    try:
        canonical_commands, clips = option_b_eval.validate_option_b_manifest(manifest_data)
    except (option_b_eval.OptionBManifestError, OverflowError) as exc:
        return {
            "gate": "GATE-VOICE-02",
            "readiness": ReadinessState.BLOCKED.value,
            "manifest_name": manifest_display,
            "manifest_sha256": manifest_sha256,
            "manifest_status": manifest_status,
            "canonical_word_count": None,
            "registered_clips": 0,
            "validated_clips": [],
            "speaker_id": None,
            "blockers": [f"Manifest validation error ({type(exc).__name__}): {exc}"],
            "owner_actions": ["Fix manifest structure/provenance errors before running GATE-VOICE-02."],
        }

    total_words = sum(cmd.word_count for cmd in canonical_commands.values())

    if len(clips) == 0:
        blockers.append("Manifest formal_accuracy_corpus.clips is empty (status: PENDING_RECORDINGS).")
    if corpus_dir is None:
        blockers.append("No --option-b-corpus-dir provided.")
    elif not corpus_dir.exists() or not corpus_dir.is_dir():
        blockers.append("Provided --option-b-corpus-dir does not exist or is not a directory.")

    if blockers:
        return {
            "gate": "GATE-VOICE-02",
            "readiness": ReadinessState.BLOCKED.value,
            "manifest_name": manifest_display,
            "manifest_sha256": manifest_sha256,
            "manifest_status": manifest_status,
            "canonical_word_count": total_words,
            "registered_clips": len(clips),
            "validated_clips": [],
            "speaker_id": None,
            "blockers": blockers,
            "owner_actions": [
                "Record the 4 canonical human commands (16 kHz, 16-bit signed PCM, mono RIFF/WAVE) using a physical microphone.",
                "Store recordings locally outside Git and register all 12 provenance fields in a local/staged manifest.",
                "Re-run preflight with --option-b-corpus-dir <LOCAL_CORPUS_DIR>.",
            ],
        }

    assert corpus_dir is not None
    validated_summary: list[dict[str, Any]] = []
    seen_file_identities: set[tuple[int, int]] = set()
    seen_audio_digests: set[str] = set()
    speaker_ids: set[str] = set()

    for clip in clips:
        try:
            validated = option_b_eval.validate_option_b_audio_file(clip, corpus_dir)
        except option_b_eval.OptionBAudioValidationError as exc:
            blockers.append(str(exc))
            continue

        audio_digest = hashlib.sha256(validated.audio_bytes).hexdigest()
        if audio_digest in option_b_eval.KNOWN_NON_HUMAN_OR_HISTORICAL_DIGESTS:
            blockers.append(
                f"Clip '{clip.filename}' matches an excluded non-human/historical fixture digest."
            )
            continue

        if audio_digest in seen_audio_digests:
            blockers.append(f"Duplicate audio content detected for '{clip.filename}'.")
            continue
        seen_audio_digests.add(audio_digest)

        try:
            st = validated.path.stat()
            if st.st_ino:
                file_id = (st.st_dev, st.st_ino)
                if file_id in seen_file_identities:
                    blockers.append(f"Hard-link/duplicate physical file detected for '{clip.filename}'.")
                    continue
                seen_file_identities.add(file_id)
        except OSError:
            pass

        speaker_ids.add(clip.consenting_speaker_id)
        validated_summary.append(
            {
                "command_id": clip.command_id,
                "filename": clip.filename,
                "sha256_digest": audio_digest,
                "size_bytes": len(validated.audio_bytes),
                "sample_rate_hz": clip.sample_rate_hz,
                "channels": clip.channels,
                "sample_format": clip.sample_format,
                "duration_seconds": round(clip.duration_seconds, 3),
                "consenting_speaker_id": clip.consenting_speaker_id,
            }
        )

    if len(speaker_ids) > 1:
        blockers.append("Multiple consenting_speaker_id values found; exactly one consistent speaker is required.")
    if manifest_status == "PENDING_RECORDINGS":
        blockers.append("Manifest status is still PENDING_RECORDINGS despite clip entries.")

    readiness = ReadinessState.READY_TO_RUN if not blockers else ReadinessState.BLOCKED
    owner_actions = (
        ["Run Option B benchmark with --option-b-corpus-dir <LOCAL_CORPUS_DIR>."]
        if readiness == ReadinessState.READY_TO_RUN
        else ["Resolve the corpus/manifest validation errors listed in blockers."]
    )
    return {
        "gate": "GATE-VOICE-02",
        "readiness": readiness.value,
        "manifest_name": manifest_display,
        "manifest_sha256": manifest_sha256,
        "manifest_status": manifest_status,
        "canonical_word_count": total_words,
        "registered_clips": len(clips),
        "validated_clips": validated_summary,
        "speaker_id": next(iter(speaker_ids)) if len(speaker_ids) == 1 else None,
        "blockers": blockers,
        "owner_actions": owner_actions,
    }


BENCHMARK_COMPATIBLE_MODELS = frozenset({"qwen3.5:2b", "qwen3.5:2b:latest"})


def check_gate_voice_04(
    expected_model: str = DEFAULT_EXPECTED_MODEL,
    gpu_telemetry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate GATE-VOICE-04 Ollama GPU co-residency readiness (read-only)."""
    gpu_info = gpu_telemetry if gpu_telemetry is not None else query_gpu_telemetry()
    normalized_model = expected_model.strip().lower()
    if normalized_model not in BENCHMARK_COMPATIBLE_MODELS:
        return {
            "gate": "GATE-VOICE-04",
            "readiness": ReadinessState.BLOCKED.value,
            "expected_model": expected_model,
            "daemon_available": False,
            "residency_state": voice_bench.OllamaResidencyState.QUERY_ERROR.value,
            "model_resident": False,
            "model_detail": f"Unsupported target '{expected_model}' for voice_bench.py",
            "model_digest": None,
            "gpu": gpu_info,
            "blockers": [
                f"Expected model '{expected_model}' is not supported by voice_bench.py "
                f"(allowed: {sorted(BENCHMARK_COMPATIBLE_MODELS)})."
            ],
            "owner_actions": ["Use `--expected-model qwen3.5:2b` matching the qualification benchmark."],
        }

    residency = voice_bench.verify_ollama_model_residency(expected_model=expected_model)

    daemon_available = residency.state != voice_bench.OllamaResidencyState.QUERY_ERROR
    is_resident = residency.state == voice_bench.OllamaResidencyState.GPU_RESIDENT
    digest_present = bool(residency.digest)

    blockers: list[str] = []
    owner_actions: list[str] = []

    if residency.state == voice_bench.OllamaResidencyState.QUERY_ERROR:
        readiness = ReadinessState.BLOCKED
        blockers.append(f"Ollama daemon unreachable or returned error: {residency.info}")
        owner_actions.append(f"Start Ollama locally (`ollama serve`) and ensure `{expected_model}` is loaded in GPU VRAM.")
    elif residency.state == voice_bench.OllamaResidencyState.NOT_RESIDENT:
        readiness = ReadinessState.BLOCKED
        blockers.append(f"Model `{expected_model}` is not GPU-resident: {residency.info}")
        owner_actions.append(f"Manually load `{expected_model}` in Ollama and verify `/api/ps` shows `size_vram > 0`.")
    elif not digest_present:
        readiness = ReadinessState.INSUFFICIENT_EVIDENCE
        blockers.append(f"Model `{expected_model}` is GPU-resident, but artifact digest is unavailable.")
        owner_actions.append("Verify Ollama `/api/ps` returns a valid `digest` for artifact continuity.")
    else:
        readiness = ReadinessState.READY_TO_RUN
        owner_actions.append("Proceed with concurrent voice benchmark while keeping model resident.")

    return {
        "gate": "GATE-VOICE-04",
        "readiness": readiness.value,
        "expected_model": expected_model,
        "daemon_available": daemon_available,
        "residency_state": residency.state.value,
        "model_resident": is_resident,
        "model_detail": residency.info,
        "model_digest": residency.digest,
        "gpu": gpu_info,
        "blockers": blockers,
        "owner_actions": owner_actions,
    }


def check_gate_voice_05(
    gate_04_result: dict[str, Any],
    gpu_telemetry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate GATE-VOICE-05 RAM readiness (idle telemetry never passes the gate)."""
    total_mb, avail_mb = voice_bench.query_system_memory_mb()
    _, proc_ws_mb, proc_priv_mb = voice_bench.query_process_memory_mb()
    gpu_info = gpu_telemetry if gpu_telemetry is not None else query_gpu_telemetry()
    top_consumers = query_top_memory_consumers(limit=5)

    blockers: list[str] = []
    owner_actions: list[str] = []

    gate_04_ready = gate_04_result.get("readiness") == ReadinessState.READY_TO_RUN.value

    if total_mb is None or avail_mb is None or proc_ws_mb is None:
        readiness = ReadinessState.INSUFFICIENT_EVIDENCE
        blockers.append("System or process RAM telemetry is incomplete.")
        owner_actions.append("Run on a Windows host with Win32 memory query support.")
    else:
        if not gate_04_ready:
            if not gate_04_result.get("model_resident"):
                blockers.append("Prerequisite GATE-VOICE-04 not satisfied: qwen3.5:2b is not resident in Ollama.")
            else:
                blockers.append(
                    "Prerequisite GATE-VOICE-04 not satisfied: qwen3.5:2b readiness is not READY_TO_RUN "
                    "(artifact digest missing or unverified)."
                )
        if avail_mb <= 1536.0:
            blockers.append(
                f"Baseline available system RAM ({avail_mb:.2f} MiB) is already at or below the 1536 MiB threshold."
            )
        if blockers:
            readiness = ReadinessState.BLOCKED
            owner_actions.append(
                "Ensure qwen3.5:2b is resident with a verified digest and execute the full concurrent benchmark to measure RAM under load."
            )
        else:
            readiness = ReadinessState.READY_TO_RUN
            owner_actions.append(
                "Idle baseline meets prerequisite; execute the actual concurrent benchmark to evaluate GATE-VOICE-05."
            )

    return {
        "gate": "GATE-VOICE-05",
        "readiness": readiness.value,
        "physical_ram_mib": round(total_mb, 2) if total_mb is not None else None,
        "available_ram_mib": round(avail_mb, 2) if avail_mb is not None else None,
        "current_python_ws_mib": round(proc_ws_mb, 2) if proc_ws_mb is not None else None,
        "current_python_private_mib": round(proc_priv_mb, 2) if proc_priv_mb is not None else None,
        "top_memory_consumers": top_consumers,
        "gpu": gpu_info,
        "resident_model_prerequisite_satisfied": gate_04_ready,
        "idle_ram_cannot_pass_gate": True,
        "historical_failure_preserved": HISTORICAL_RAM_FAILURE,
        "blockers": blockers,
        "owner_actions": owner_actions,
    }


def check_gate_voice_06() -> dict[str, Any]:
    """Evaluate GATE-VOICE-06 disk retention & buffer-zeroization audit readiness."""
    elevated = is_process_elevated()
    logman_path = shutil.which("logman")
    tracerpt_path = shutil.which("tracerpt")
    file_provider_ok, file_provider_err = (
        check_etw_provider_available("Microsoft-Windows-Kernel-File")
        if logman_path
        else (False, "logman.exe not found on PATH")
    )
    zeroization_tests_present = (REPO_ROOT / "tests" / "test_voice_runtime_slice.py").is_file()

    blockers: list[str] = []
    if not logman_path or not tracerpt_path:
        readiness = ReadinessState.INSUFFICIENT_EVIDENCE
        if not logman_path:
            blockers.append("logman.exe not found on PATH.")
        if not tracerpt_path:
            blockers.append("tracerpt.exe not found on PATH.")
    elif not file_provider_ok:
        readiness = ReadinessState.INSUFFICIENT_EVIDENCE
        blockers.append(file_provider_err or "Microsoft-Windows-Kernel-File ETW provider unavailable.")
    elif not elevated:
        readiness = ReadinessState.BLOCKED
        blockers.append("Current shell is not elevated (Administrator privileges required for kernel ETW file tracing).")
    else:
        readiness = ReadinessState.READY_TO_RUN

    owner_actions = (
        ["Run the prescribed elevated ETW file trace alongside `voice_bench.py`."]
        if readiness == ReadinessState.READY_TO_RUN
        else ["Open an Administrator PowerShell and run the prescribed ETW trace commands."]
    )
    return {
        "gate": "GATE-VOICE-06",
        "readiness": readiness.value,
        "elevated": elevated,
        "logman_available": bool(logman_path),
        "tracerpt_available": bool(tracerpt_path),
        "providers": {"Microsoft-Windows-Kernel-File": file_provider_ok},
        "buffer_zeroization_tests_present": zeroization_tests_present,
        "owner_run_commands": _build_owner_etw_commands(),
        "blockers": blockers,
        "owner_actions": owner_actions,
    }


def check_gate_voice_07() -> dict[str, Any]:
    """Evaluate GATE-VOICE-07 network & DNS ETW audit readiness."""
    elevated = is_process_elevated()
    logman_path = shutil.which("logman")
    tracerpt_path = shutil.which("tracerpt")
    dns_ok, dns_err = (
        check_etw_provider_available("Microsoft-Windows-DNS-Client")
        if logman_path
        else (False, "logman.exe not found on PATH")
    )
    tcpip_ok, tcpip_err = (
        check_etw_provider_available("Microsoft-Windows-TCPIP")
        if logman_path
        else (False, "logman.exe not found on PATH")
    )

    blockers: list[str] = []
    if not logman_path or not tracerpt_path:
        readiness = ReadinessState.INSUFFICIENT_EVIDENCE
        if not logman_path:
            blockers.append("logman.exe not found on PATH.")
        if not tracerpt_path:
            blockers.append("tracerpt.exe not found on PATH.")
    elif not dns_ok or not tcpip_ok:
        readiness = ReadinessState.INSUFFICIENT_EVIDENCE
        if not dns_ok:
            blockers.append(dns_err or "Microsoft-Windows-DNS-Client ETW provider unavailable.")
        if not tcpip_ok:
            blockers.append(tcpip_err or "Microsoft-Windows-TCPIP ETW provider unavailable.")
    elif not elevated:
        readiness = ReadinessState.BLOCKED
        blockers.append("Current shell is not elevated (Administrator privileges required for ETW DNS/TCPIP tracing).")
    else:
        readiness = ReadinessState.READY_TO_RUN

    owner_actions = (
        ["Run the prescribed elevated ETW DNS/TCPIP trace alongside `voice_bench.py`."]
        if readiness == ReadinessState.READY_TO_RUN
        else ["Open an Administrator PowerShell and run the prescribed ETW DNS/TCPIP trace commands."]
    )
    return {
        "gate": "GATE-VOICE-07",
        "readiness": readiness.value,
        "elevated": elevated,
        "logman_available": bool(logman_path),
        "tracerpt_available": bool(tracerpt_path),
        "providers": {
            "Microsoft-Windows-DNS-Client": dns_ok,
            "Microsoft-Windows-TCPIP": tcpip_ok,
        },
        "socket_snapshot_insufficient": True,
        "owner_run_commands": _build_owner_etw_commands(),
        "blockers": blockers,
        "owner_actions": owner_actions,
    }


def collect_step_b_preflight_report(
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    corpus_dir: Path | None = None,
    expected_model: str = DEFAULT_EXPECTED_MODEL,
) -> dict[str, Any]:
    """Collect read-only Step B readiness report across all five mandatory gates."""
    commit_sha, is_clean = voice_bench.query_git_commit(REPO_ROOT)
    is_dirty = (not is_clean) if is_clean is not None else None
    gpu_telemetry = query_gpu_telemetry()

    gate_02 = check_gate_voice_02(manifest_path=manifest_path, corpus_dir=corpus_dir)
    gate_04 = check_gate_voice_04(expected_model=expected_model, gpu_telemetry=gpu_telemetry)
    gate_05 = check_gate_voice_05(gate_04_result=gate_04, gpu_telemetry=gpu_telemetry)
    gate_06 = check_gate_voice_06()
    gate_07 = check_gate_voice_07()

    gates = {
        "GATE-VOICE-02": gate_02,
        "GATE-VOICE-04": gate_04,
        "GATE-VOICE-05": gate_05,
        "GATE-VOICE-06": gate_06,
        "GATE-VOICE-07": gate_07,
    }

    return {
        "report_type": "P11.3_STEP_B_READINESS_PREFLIGHT",
        "read_only": True,
        "verdict_note": "Readiness states (READY_TO_RUN / BLOCKED / INSUFFICIENT_EVIDENCE) are not PASS/FAIL verdicts.",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "source_commit_sha": commit_sha,
        "repo_dirty": is_dirty,
        "host": {
            "os": platform.platform(),
            "python_version": platform.python_version(),
            "processor": platform.processor(),
            "elevated": is_process_elevated(),
            "physical_ram_mib": gate_05["physical_ram_mib"],
            "available_ram_mib": gate_05["available_ram_mib"],
            "gpu": gpu_telemetry,
        },
        "gates": gates,
    }


def render_terminal_report(report: dict[str, Any]) -> str:
    """Format the preflight report as a readable terminal summary."""
    lines = [
        "=== PICO P11.3 Step B Qualification Readiness Preflight (Read-Only) ===",
        f"Timestamp (UTC): {report['timestamp_utc']}",
        f"Source Commit  : {report['source_commit_sha']}",
        f"Host OS        : {report['host']['os']}",
        f"Elevated Shell : {report['host']['elevated']}",
        f"System RAM     : avail={report['host']['available_ram_mib']} MiB / total={report['host']['physical_ram_mib']} MiB",
        "",
        "Gate Readiness Summary (NOT PASS/FAIL verdicts):",
    ]
    for gate_id, info in report["gates"].items():
        lines.append(f"  - {gate_id}: {info['readiness']}")
        for blocker in info.get("blockers", []):
            lines.append(f"      Blocker: {blocker}")
        for action in info.get("owner_actions", []):
            lines.append(f"      Action : {action}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only readiness preflight for PICO P11.3 Step B hardware qualification."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST_PATH,
        help="Path to Option B corpus manifest JSON (default: docs/evaluation/voice_corpus_manifest.json).",
    )
    parser.add_argument(
        "--option-b-corpus-dir",
        type=Path,
        default=None,
        help="Optional path to local Option B human WAV recordings directory.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Optional local directory to write machine-readable JSON preflight report.",
    )
    parser.add_argument(
        "--expected-model",
        type=str,
        default=DEFAULT_EXPECTED_MODEL,
        help="Expected resident Ollama model tag (default: qwen3.5:2b).",
    )
    args = parser.parse_args(argv)

    report = collect_step_b_preflight_report(
        manifest_path=args.manifest,
        corpus_dir=args.option_b_corpus_dir,
        expected_model=args.expected_model,
    )
    print(render_terminal_report(report))

    if args.output_dir is not None:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        out_path = args.output_dir / "p11_3_step_b_preflight_report.json"
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"\nJSON report written to: {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
