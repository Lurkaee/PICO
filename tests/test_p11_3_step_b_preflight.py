"""Unit tests for tools/bench/p11_3_step_b_preflight.py (strictly mocked/offline)."""

from __future__ import annotations

import hashlib
import io
import json
import wave
from pathlib import Path
from typing import Any

import pytest

from tools.bench import option_b_eval, p11_3_step_b_preflight as preflight, voice_bench


CANONICAL_COMMANDS = [
    {
        "command_id": "cmd_short_1s",
        "canonical_text": "PICO stop.",
        "word_count": 2,
        "description": "Short stop command",
    },
    {
        "command_id": "cmd_query_3s",
        "canonical_text": "What tasks are currently waiting for my approval?",
        "word_count": 8,
        "description": "Approval query",
    },
    {
        "command_id": "cmd_workflow_5s",
        "canonical_text": "Summarize the latest system logs and create a new draft task for review.",
        "word_count": 13,
        "description": "Workflow command",
    },
    {
        "command_id": "cmd_dictation_10s",
        "canonical_text": (
            "We need to verify the database migrations, ensure all foreign key constraints are "
            "enabled, and check that the memory service cleans up expired working memories automatically."
        ),
        "word_count": 26,
        "description": "Dictation command",
    },
]


def _make_pcm_wav(duration_s: float = 0.5, sample_rate: int = 16000, channels: int = 1, marker: int = 1) -> bytes:
    buf = io.BytesIO()
    n_frames = max(1, int(sample_rate * duration_s))
    sample = (marker & 0x7F).to_bytes(2, "little", signed=True)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(sample * n_frames * channels)
    return buf.getvalue()


def _build_valid_corpus(tmp_path: Path, status: str = "RECORDED") -> tuple[Path, Path]:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    clips = []
    for idx, cmd in enumerate(CANONICAL_COMMANDS, start=1):
        wav_bytes = _make_pcm_wav(duration_s=0.5 + idx * 0.1, marker=idx)
        fn = f"{cmd['command_id']}.wav"
        (corpus_dir / fn).write_bytes(wav_bytes)
        clips.append(
            {
                "command_id": cmd["command_id"],
                "filename": fn,
                "sha256_digest": hashlib.sha256(wav_bytes).hexdigest(),
                "size_bytes": len(wav_bytes),
                "sample_rate_hz": 16000,
                "channels": 1,
                "sample_format": "16-bit signed PCM (little-endian)",
                "duration_seconds": round(0.5 + idx * 0.1, 3),
                "consenting_speaker_id": "speaker_test_01",
                "physical_microphone_model": "Test USB Mic",
                "acoustic_environment_description": "Quiet test room",
                "ground_truth_transcript": cmd["canonical_text"],
            }
        )
    manifest = {
        "formal_accuracy_corpus": {
            "status": status,
            "total_reference_words": 49,
            "canonical_commands": CANONICAL_COMMANDS,
            "clips": clips,
        }
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest_path, corpus_dir


def test_gate_02_complete_valid_corpus(tmp_path: Path) -> None:
    manifest_path, corpus_dir = _build_valid_corpus(tmp_path)
    res = preflight.check_gate_voice_02(manifest_path=manifest_path, corpus_dir=corpus_dir)
    assert res["readiness"] == preflight.ReadinessState.READY_TO_RUN.value
    assert res["canonical_word_count"] == 49
    assert res["registered_clips"] == 4
    assert res["speaker_id"] == "speaker_test_01"
    assert res["blockers"] == []


def test_gate_02_missing_corpus_and_missing_clips(tmp_path: Path) -> None:
    manifest_path, _ = _build_valid_corpus(tmp_path, status="PENDING_RECORDINGS")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["formal_accuracy_corpus"]["clips"] = []
    manifest_path.write_text(json.dumps(data), encoding="utf-8")

    res = preflight.check_gate_voice_02(manifest_path=manifest_path, corpus_dir=None)
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert any("empty" in b for b in res["blockers"])
    assert any("No --option-b-corpus-dir" in b for b in res["blockers"])


def test_gate_02_missing_corpus_dir(tmp_path: Path) -> None:
    manifest_path, _ = _build_valid_corpus(tmp_path)
    res = preflight.check_gate_voice_02(manifest_path=manifest_path, corpus_dir=tmp_path / "does_not_exist")
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert any("does not exist" in b for b in res["blockers"])


def test_gate_02_duplicate_command_ids(tmp_path: Path) -> None:
    manifest_path, corpus_dir = _build_valid_corpus(tmp_path)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["formal_accuracy_corpus"]["clips"][1]["command_id"] = "cmd_short_1s"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")

    res = preflight.check_gate_voice_02(manifest_path=manifest_path, corpus_dir=corpus_dir)
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert any("Duplicate" in b for b in res["blockers"])


def test_gate_02_incomplete_provenance(tmp_path: Path) -> None:
    manifest_path, corpus_dir = _build_valid_corpus(tmp_path)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    del data["formal_accuracy_corpus"]["clips"][0]["physical_microphone_model"]
    manifest_path.write_text(json.dumps(data), encoding="utf-8")

    res = preflight.check_gate_voice_02(manifest_path=manifest_path, corpus_dir=corpus_dir)
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert any("physical_microphone_model" in b for b in res["blockers"])


def test_gate_02_invalid_wav_metadata(tmp_path: Path) -> None:
    manifest_path, corpus_dir = _build_valid_corpus(tmp_path)
    bad_wav = _make_pcm_wav(sample_rate=44100)
    bad_path = corpus_dir / "cmd_short_1s.wav"
    bad_path.write_bytes(bad_wav)

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["formal_accuracy_corpus"]["clips"][0]["sha256_digest"] = hashlib.sha256(bad_wav).hexdigest()
    data["formal_accuracy_corpus"]["clips"][0]["size_bytes"] = len(bad_wav)
    manifest_path.write_text(json.dumps(data), encoding="utf-8")

    res = preflight.check_gate_voice_02(manifest_path=manifest_path, corpus_dir=corpus_dir)
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert any("16000" in b or "sample rate" in b.lower() for b in res["blockers"])


def test_gate_02_unsafe_path_traversal(tmp_path: Path) -> None:
    manifest_path, corpus_dir = _build_valid_corpus(tmp_path)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["formal_accuracy_corpus"]["clips"][0]["filename"] = "../outside.wav"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")

    res = preflight.check_gate_voice_02(manifest_path=manifest_path, corpus_dir=corpus_dir)
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert any("traversal" in b.lower() or "relative" in b.lower() for b in res["blockers"])


def test_gate_02_symlink_escape_rejected(tmp_path: Path) -> None:
    manifest_path, corpus_dir = _build_valid_corpus(tmp_path)
    outside = tmp_path / "outside.wav"
    outside.write_bytes(_make_pcm_wav(marker=99))
    link_path = corpus_dir / "cmd_short_1s.wav"
    link_path.unlink()
    try:
        link_path.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable in this environment: {exc}")

    res = preflight.check_gate_voice_02(manifest_path=manifest_path, corpus_dir=corpus_dir)
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert any("symlink" in b.lower() for b in res["blockers"])


def test_gate_04_ollama_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        voice_bench,
        "verify_ollama_model_residency",
        lambda expected_model="qwen3.5:2b": voice_bench.OllamaResidencyResult(
            voice_bench.OllamaResidencyState.QUERY_ERROR,
            "Connection refused",
            None,
        ),
    )
    res = preflight.check_gate_voice_04(
        gpu_telemetry={"available": False, "error": "nvidia-smi missing", "gpus": []}
    )
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert res["daemon_available"] is False
    assert res["model_resident"] is False


def test_gate_04_ollama_online_model_not_resident(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        voice_bench,
        "verify_ollama_model_residency",
        lambda expected_model="qwen3.5:2b": voice_bench.OllamaResidencyResult(
            voice_bench.OllamaResidencyState.NOT_RESIDENT,
            "No models currently resident",
            None,
        ),
    )
    res = preflight.check_gate_voice_04(
        gpu_telemetry={"available": True, "error": None, "gpus": [{"name": "RTX 3050", "vram_total_mib": 4094, "vram_used_mib": 0, "vram_free_mib": 3892}]}
    )
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert res["daemon_available"] is True
    assert res["model_resident"] is False


def test_gate_04_resident_model_digest_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        voice_bench,
        "verify_ollama_model_residency",
        lambda expected_model="qwen3.5:2b": voice_bench.OllamaResidencyResult(
            voice_bench.OllamaResidencyState.GPU_RESIDENT,
            "qwen3.5:2b resident",
            None,
        ),
    )
    res = preflight.check_gate_voice_04(
        gpu_telemetry={"available": True, "error": None, "gpus": []}
    )
    assert res["readiness"] == preflight.ReadinessState.INSUFFICIENT_EVIDENCE.value
    assert res["model_resident"] is True
    assert res["model_digest"] is None


def test_query_gpu_telemetry_missing_nvidia_smi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight.shutil, "which", lambda name: None)
    gpu = preflight.query_gpu_telemetry()
    assert gpu["available"] is False
    assert "nvidia-smi" in (gpu["error"] or "")


def test_gate_05_incomplete_hardware_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_bench, "query_system_memory_mb", lambda: (None, None))
    monkeypatch.setattr(voice_bench, "query_process_memory_mb", lambda: (None, None, None))
    monkeypatch.setattr(preflight, "query_top_memory_consumers", lambda limit=5: [])

    res = preflight.check_gate_voice_05(
        gate_04_result={"model_resident": True},
        gpu_telemetry={"available": False, "error": "missing", "gpus": []},
    )
    assert res["readiness"] == preflight.ReadinessState.INSUFFICIENT_EVIDENCE.value
    assert res["idle_ram_cannot_pass_gate"] is True
    assert "863.1 MB" in res["historical_failure_preserved"]


def test_gates_06_07_non_elevated_and_missing_etw_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight, "is_process_elevated", lambda: False)
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"C:\\Windows\\System32\\{name}.exe")
    monkeypatch.setattr(preflight, "check_etw_provider_available", lambda p: (True, None))

    g06 = preflight.check_gate_voice_06()
    g07 = preflight.check_gate_voice_07()
    assert g06["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert g07["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert g07["socket_snapshot_insufficient"] is True

    # Missing ETW provider -> INSUFFICIENT_EVIDENCE even if elevated
    monkeypatch.setattr(preflight, "is_process_elevated", lambda: True)
    monkeypatch.setattr(preflight, "check_etw_provider_available", lambda p: (False, "Provider missing"))
    assert preflight.check_gate_voice_06()["readiness"] == preflight.ReadinessState.INSUFFICIENT_EVIDENCE.value
    assert preflight.check_gate_voice_07()["readiness"] == preflight.ReadinessState.INSUFFICIENT_EVIDENCE.value


def test_main_writes_local_json_without_touching_corpus_or_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_path, corpus_dir = _build_valid_corpus(tmp_path)
    out_dir = tmp_path / "out"
    before_corpus_files = {p.name: p.read_bytes() for p in corpus_dir.iterdir()}

    monkeypatch.setattr(
        voice_bench,
        "verify_ollama_model_residency",
        lambda expected_model="qwen3.5:2b": voice_bench.OllamaResidencyResult(
            voice_bench.OllamaResidencyState.GPU_RESIDENT,
            "qwen3.5:2b resident",
            "sha256:abc123",
        ),
    )
    monkeypatch.setattr(preflight, "query_gpu_telemetry", lambda: {"available": True, "error": None, "gpus": []})
    monkeypatch.setattr(voice_bench, "query_system_memory_mb", lambda: (16000.0, 4000.0))
    monkeypatch.setattr(voice_bench, "query_process_memory_mb", lambda: (50.0, 40.0, 40.0))
    monkeypatch.setattr(preflight, "query_top_memory_consumers", lambda limit=5: [])
    monkeypatch.setattr(preflight, "is_process_elevated", lambda: False)
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"C:\\Windows\\System32\\{name}.exe")
    monkeypatch.setattr(preflight, "check_etw_provider_available", lambda p: (True, None))

    rc = preflight.main(
        [
            "--manifest",
            str(manifest_path),
            "--option-b-corpus-dir",
            str(corpus_dir),
            "--output-dir",
            str(out_dir),
        ]
    )
    assert rc == 0

    report_path = out_dir / "p11_3_step_b_preflight_report.json"
    assert report_path.is_file()
    payload: dict[str, Any] = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["read_only"] is True
    assert payload["gates"]["GATE-VOICE-02"]["readiness"] == "READY_TO_RUN"
    assert payload["gates"]["GATE-VOICE-04"]["readiness"] == "READY_TO_RUN"
    assert payload["gates"]["GATE-VOICE-05"]["readiness"] == "READY_TO_RUN"
    assert payload["gates"]["GATE-VOICE-06"]["readiness"] == "BLOCKED"
    assert payload["gates"]["GATE-VOICE-07"]["readiness"] == "BLOCKED"
    # Verify source corpus untouched
    after_corpus_files = {p.name: p.read_bytes() for p in corpus_dir.iterdir()}
    assert after_corpus_files == before_corpus_files


def test_gate_05_blocks_when_gate_04_resident_but_digest_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_bench, "query_system_memory_mb", lambda: (16000.0, 4000.0))
    monkeypatch.setattr(voice_bench, "query_process_memory_mb", lambda: (50.0, 40.0, 40.0))
    monkeypatch.setattr(preflight, "query_top_memory_consumers", lambda limit=5: [])

    res = preflight.check_gate_voice_05(
        gate_04_result={
            "readiness": preflight.ReadinessState.INSUFFICIENT_EVIDENCE.value,
            "model_resident": True,
            "model_digest": None,
        },
        gpu_telemetry={"available": True, "error": None, "gpus": []},
    )
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert res["resident_model_prerequisite_satisfied"] is False
    assert res["idle_ram_cannot_pass_gate"] is True
    assert any("READY_TO_RUN" in b for b in res["blockers"])


def test_etw_commands_and_owner_guide_consistency() -> None:
    cmds = preflight._build_owner_etw_commands()
    joined = "\n".join(cmds)
    assert "tools/bench/run_step_b_etw_audit.ps1" in joined
    assert "-ManifestPath <LOCAL_MANIFEST_JSON>" in joined
    assert "-OptionBCorpusDir <LOCAL_CORPUS_DIR>" in joined
    assert "-OutputDir <LOCAL_OUTPUT_DIR>" in joined

    guide_path = preflight.REPO_ROOT / "docs" / "evaluation" / "p11-3-step-b-owner-run-guide.md"
    guide_text = guide_path.read_text(encoding="utf-8")
    assert "tools/bench/run_step_b_etw_audit.ps1" in guide_text
    assert r"C:\Temp\pico-step-b-audit" in guide_text
    assert "pico_step_b-audit" not in guide_text
    assert "stage_windows_bundle.py" not in guide_text
    assert "tools/whisper_shim/README.md" in guide_text
    assert r"%LOCALAPPDATA%\PICO\models\whisper\ggml-base.en-q8_0.bin" in guide_text
    assert "ollama list" in guide_text
    assert "/api/generate" in guide_text
    assert "keep_alive" in guide_text
    assert "ollama stop" in guide_text
    assert "--manifest <LOCAL_MANIFEST_JSON>" in guide_text
    assert "127.0.0.1:11434" in guide_text


def test_run_step_b_etw_audit_ps1_aborts_and_stops_trace_on_provider_failure(tmp_path: Path) -> None:
    import os
    import subprocess

    script_path = preflight.REPO_ROOT / "tools" / "bench" / "run_step_b_etw_audit.ps1"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    call_log = tmp_path / "calls.log"
    audit_root = tmp_path / "audit_root"
    out_dir = tmp_path / "out"

    (bin_dir / "logman.cmd").write_text(
        "@echo off\n"
        f"echo logman %*>> \"{call_log}\"\n"
        "echo %* | findstr /C:\"Microsoft-Windows-DNS-Client\" >nul\n"
        "if not errorlevel 1 exit /b 5\n"
        "exit /b 0\n",
        encoding="utf-8",
    )
    (bin_dir / "tracerpt.cmd").write_text(
        "@echo off\n"
        f"echo tracerpt %*>> \"{call_log}\"\n"
        "exit /b 0\n",
        encoding="utf-8",
    )
    fake_py = bin_dir / "fake_python.cmd"
    fake_py.write_text(
        "@echo off\n"
        f"echo python %*>> \"{call_log}\"\n"
        "exit /b 0\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir};{env.get('PATH', '')}"
    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
            "-ManifestPath",
            str(tmp_path / "m.json"),
            "-OptionBCorpusDir",
            str(tmp_path / "corpus"),
            "-OutputDir",
            str(out_dir),
            "-AuditRoot",
            str(audit_root),
            "-PythonExe",
            str(fake_py),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    log_text = call_log.read_text(encoding="utf-8")
    assert "logman create trace pico_step_b_etw" in log_text
    assert "logman stop pico_step_b_etw -ets" in log_text
    assert "voice_bench.py" not in log_text
    assert "tracerpt" not in log_text
    assert not list(audit_root.rglob("*.xml"))


def _build_etw_xml(
    *,
    events_lost_values: tuple[str, ...] = ("       0",),
    buffers_lost_values: tuple[str, ...] = ("       0",),
    include_header_event: bool = True,
    extra_events_xml: str = "",
) -> str:
    header_xml = ""
    if include_header_event:
        data_nodes = "".join(f'<Data Name="EventsLost">{v}</Data>' for v in events_lost_values) + "".join(
            f'<Data Name="BuffersLost">{v}</Data>' for v in buffers_lost_values
        )
        header_xml = (
            '  <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">\n'
            '    <System><Provider Guid="{9e814aad-3204-11d2-9a82-006008a86939}" />'
            "<EventID>0</EventID><Version>2</Version><Opcode>0</Opcode></System>\n"
            f'    <EventData><Data Name="BufferSize">    4096</Data>{data_nodes}</EventData>\n'
            '    <RenderingInfo Culture="en-IN"><Opcode>Header</Opcode><Provider>MSNT_SystemTrace</Provider>'
            '<EventName xmlns="http://schemas.microsoft.com/win/2004/08/events/trace">EventTrace</EventName>'
            "</RenderingInfo>\n"
            '    <ExtendedTracingInfo xmlns="http://schemas.microsoft.com/win/2004/08/events/trace">'
            "<EventGuid>{68fdd900-4a3e-11d1-84f4-0000f80464e3}</EventGuid></ExtendedTracingInfo>\n"
            "  </Event>\n"
        )
    return f'<?xml version="1.0" encoding="utf-8"?>\n<Events>\n{header_xml}{extra_events_xml}</Events>\n'


def _run_etw_audit_ps1(
    tmp_path: Path,
    *,
    summary_text: str | None = (
        "Files Processed:\r\n"
        "        C:\\Temp\\pico_step_b.etl\r\n"
        "Total Buffers Processed 8\r\n"
        "Total Events  Processed 16\r\n"
        "Total Events  Lost      0\r\n"
    ),
    xml_text: str | None = None,
    tracerpt_rc: int = 0,
    logman_stop_rc: int = 0,
    logman_update_rc: int = 0,
    python_rc: int = 0,
):
    import os
    import subprocess

    if xml_text is None:
        xml_text = _build_etw_xml(
            extra_events_xml=(
                '  <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">\n'
                "    <System><EventID>1</EventID><Opcode>1</Opcode></System>\n"
                '    <EventData><Data Name="FileName">C:\\Windows\\System32\\ntdll.dll</Data></EventData>\n'
                "  </Event>\n"
            )
        )

    script_path = preflight.REPO_ROOT / "tools" / "bench" / "run_step_b_etw_audit.ps1"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    call_log = tmp_path / "calls.log"
    audit_root = tmp_path / "audit_root"
    out_dir = tmp_path / "out"

    (bin_dir / "logman.cmd").write_text(
        "@echo off\n"
        f'echo logman %*>> "{call_log}"\n'
        f'if /i "%~1"=="update" exit /b {logman_update_rc}\n'
        f'if /i "%~1"=="stop" exit /b {logman_stop_rc}\n'
        "exit /b 0\n",
        encoding="utf-8",
    )

    tracerpt_lines = [
        "@echo off",
        f'echo tracerpt %*>> "{call_log}"',
    ]
    if summary_text is not None:
        summary_fixture = tmp_path / "summary_fixture.txt"
        summary_fixture.write_bytes(summary_text.encode("utf-8"))
        tracerpt_lines.append(f'copy /y "{summary_fixture}" "%~dp1pico_step_b_summary.txt" >nul')
    if xml_text is not None:
        xml_fixture = tmp_path / "xml_fixture.xml"
        xml_fixture.write_bytes(xml_text.encode("utf-8"))
        tracerpt_lines.append(f'copy /y "{xml_fixture}" "%~dp1pico_step_b_events.xml" >nul')
    tracerpt_lines.append(f"exit /b {tracerpt_rc}")
    (bin_dir / "tracerpt.cmd").write_text("\n".join(tracerpt_lines) + "\n", encoding="utf-8")

    fake_py = bin_dir / "fake_python.cmd"
    fake_py.write_text(
        "@echo off\n"
        f'echo python %*>> "{call_log}"\n'
        f"exit /b {python_rc}\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir};{env.get('PATH', '')}"
    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
            "-ManifestPath",
            str(tmp_path / "m.json"),
            "-OptionBCorpusDir",
            str(tmp_path / "corpus"),
            "-OutputDir",
            str(out_dir),
            "-AuditRoot",
            str(audit_root),
            "-PythonExe",
            str(fake_py),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, call_log, audit_root


def test_run_step_b_etw_audit_ps1_creates_unique_run_dir_and_exports_on_success(tmp_path: Path) -> None:
    proc, call_log, audit_root = _run_etw_audit_ps1(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "EVENTS_LOST: 0" in proc.stdout
    assert "BUFFERS_LOST: 0" in proc.stdout
    assert "SUMMARY_PATH:" in proc.stdout
    assert "AUDIT_COMPLETE:" in proc.stdout
    log_text = call_log.read_text(encoding="utf-8")
    assert "--manifest-path" in log_text
    assert "--option-b-corpus-dir" in log_text
    assert "--output-json" in log_text
    assert "--output-md" in log_text
    assert "tracerpt" in log_text
    assert "-summary" in log_text
    run_dirs = [p for p in audit_root.iterdir() if p.is_dir() and p.name.startswith("run_")]
    assert len(run_dirs) == 1
    assert (run_dirs[0] / "pico_step_b_summary.txt").is_file()
    assert (run_dirs[0] / "pico_step_b_events.xml").is_file()


def test_run_step_b_etw_audit_ps1_fails_on_nonzero_events_lost(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(
        tmp_path,
        summary_text="Total Buffers Processed 8\r\nTotal Events  Processed 16\r\nTotal Events  Lost      3\r\n",
        xml_text=_build_etw_xml(events_lost_values=("       3",), buffers_lost_values=("       0",)),
    )
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "incomplete" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_fails_on_nonzero_buffers_lost(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(
        tmp_path,
        xml_text=_build_etw_xml(events_lost_values=("       0",), buffers_lost_values=("       2",)),
    )
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "incomplete" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_fails_on_missing_events_lost_counter(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(
        tmp_path,
        summary_text="Total Buffers Processed 8\r\nTotal Events  Processed 16\r\n",
    )
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "missing 'events lost'" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_fails_on_missing_buffers_lost_counter(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(
        tmp_path,
        xml_text=_build_etw_xml(events_lost_values=("       0",), buffers_lost_values=()),
    )
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "bufferslost" in proc.stderr.lower()


@pytest.mark.parametrize(
    "bad_summary",
    [
        "Total Events  Lost      abc\r\n",
        "Total Events  Lost      0\r\nTotal Events  Lost      0\r\n",
        "   \r\n",
    ],
    ids=["malformed-non-integer", "ambiguous-duplicate", "empty-summary"],
)
def test_run_step_b_etw_audit_ps1_fails_on_malformed_or_ambiguous_summary(
    tmp_path: Path, bad_summary: str
) -> None:
    proc, _, _ = _run_etw_audit_ps1(tmp_path, summary_text=bad_summary)
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "trace integrity validation failed" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_fails_when_tracerpt_fails(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(tmp_path, tracerpt_rc=1)
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "tracerpt" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_preserves_error_when_trace_stop_fails(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(tmp_path, logman_stop_rc=1)
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "logman stop failed" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_rejects_duplicate_identical_events_lost_nodes(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(
        tmp_path,
        xml_text=_build_etw_xml(events_lost_values=("       0", "       0"), buffers_lost_values=("       0",)),
    )
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "ambiguous duplicate" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_rejects_duplicate_identical_buffers_lost_nodes(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(
        tmp_path,
        xml_text=_build_etw_xml(events_lost_values=("       0",), buffers_lost_values=("       0", "       0")),
    )
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "ambiguous duplicate" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_rejects_conflicting_duplicate_xml_counters(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(
        tmp_path,
        xml_text=_build_etw_xml(events_lost_values=("       0", "       2"), buffers_lost_values=("       0",)),
    )
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "ambiguous duplicate" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_rejects_counters_only_in_unrelated_event(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(
        tmp_path,
        xml_text=_build_etw_xml(
            include_header_event=False,
            extra_events_xml=(
                '  <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">\n'
                "    <System><EventID>99</EventID></System>\n"
                '    <EventData><Data Name="EventsLost">0</Data><Data Name="BuffersLost">0</Data></EventData>\n'
                '    <RenderingInfo><Opcode>Info</Opcode><EventName xmlns="http://schemas.microsoft.com/win/2004/08/events/trace">FakeProvider</EventName></RenderingInfo>\n'
                "  </Event>\n"
            ),
        ),
    )
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "missing eventtrace header" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_rejects_missing_event_trace_header(tmp_path: Path) -> None:
    proc, _, _ = _run_etw_audit_ps1(tmp_path, xml_text=_build_etw_xml(include_header_event=False))
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "missing eventtrace header" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_reports_cleanup_failure_after_provider_failure(tmp_path: Path) -> None:
    proc, call_log, _ = _run_etw_audit_ps1(tmp_path, logman_update_rc=5, logman_stop_rc=2)
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    stderr_lower = proc.stderr.lower()
    assert "logman update" in stderr_lower
    assert "etw cleanup failed" in stderr_lower
    assert "logman stop pico_step_b_etw -ets" in stderr_lower
    assert "tracerpt" not in call_log.read_text(encoding="utf-8")


def test_run_step_b_etw_audit_ps1_reports_cleanup_failure_after_benchmark_failure(tmp_path: Path) -> None:
    proc, call_log, _ = _run_etw_audit_ps1(tmp_path, python_rc=7, logman_stop_rc=3)
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    stderr_lower = proc.stderr.lower()
    assert "voice_bench.py failed with exit code 7" in stderr_lower
    assert "etw cleanup failed" in stderr_lower
    assert "logman stop pico_step_b_etw -ets" in stderr_lower
    assert "tracerpt" not in call_log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "bad_summary",
    [
        "Total Events  Lost      0\r\nTotal Events  Lost      abc\r\n",
        "Total Events  Lost      0\r\nTotal Events  Lost      0 malformed-extra\r\n",
        "Total Events  Lost      0\r\nTotal Events  Lost\r\n",
        "Total Events  Lost      0\r\nTotal Buffers Lost      2 malformed-extra\r\n",
        "Total Events  Lost      0\r\nTotal Buffers Lost      0\r\nTotal Buffers Lost      0 extra\r\n",
        "Total Events  Lost      0 extra\r\nTotal Buffers Lost      abc\r\n",
    ],
    ids=[
        "valid-events-then-malformed-dup",
        "valid-events-then-trailing-tokens-dup",
        "valid-events-then-empty-dup",
        "malformed-optional-buffers-lost",
        "valid-buffers-then-malformed-dup",
        "multiple-malformed-counters",
    ],
)
def test_run_step_b_etw_audit_ps1_rejects_malformed_or_duplicate_summary_lines(
    tmp_path: Path, bad_summary: str
) -> None:
    proc, _, _ = _run_etw_audit_ps1(tmp_path, summary_text=bad_summary)
    assert proc.returncode != 0
    assert "AUDIT_COMPLETE:" not in proc.stdout
    assert "EVENTS_LOST:" not in proc.stdout
    assert "BUFFERS_LOST:" not in proc.stdout
    assert "trace integrity validation failed" in proc.stderr.lower()


def test_run_step_b_etw_audit_ps1_allows_absent_summary_buffers_lost_with_valid_xml_header(
    tmp_path: Path,
) -> None:
    proc, _, _ = _run_etw_audit_ps1(
        tmp_path,
        summary_text="Total Buffers Processed 8\r\nTotal Events  Processed 16\r\nTotal Events  Lost      0\r\n",
        xml_text=_build_etw_xml(events_lost_values=("       0",), buffers_lost_values=("       0",)),
    )
    assert proc.returncode == 0, proc.stderr
    assert "EVENTS_LOST: 0" in proc.stdout
    assert "BUFFERS_LOST: 0" in proc.stdout
    assert "AUDIT_COMPLETE:" in proc.stdout


def test_gate_02_overflow_duration_handled_as_blocked(tmp_path: Path) -> None:
    manifest_path, corpus_dir = _build_valid_corpus(tmp_path)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["formal_accuracy_corpus"]["clips"][0]["duration_seconds"] = 10**400
    manifest_path.write_text(json.dumps(data), encoding="utf-8")

    res = preflight.check_gate_voice_02(manifest_path=manifest_path, corpus_dir=corpus_dir)
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert any("OverflowError" in b for b in res["blockers"])


def test_gate_04_rejects_benchmark_incompatible_model_override() -> None:
    res = preflight.check_gate_voice_04(
        expected_model="qwen3.5:2b-instruct",
        gpu_telemetry={"available": True, "error": None, "gpus": []},
    )
    assert res["readiness"] == preflight.ReadinessState.BLOCKED.value
    assert any("not supported by voice_bench.py" in b for b in res["blockers"])


def test_process_memory_tuple_order_and_repo_dirty_inversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_path, corpus_dir = _build_valid_corpus(tmp_path)
    monkeypatch.setattr(voice_bench, "query_git_commit", lambda root=None: ("abc123", True))
    monkeypatch.setattr(
        voice_bench,
        "verify_ollama_model_residency",
        lambda expected_model="qwen3.5:2b": voice_bench.OllamaResidencyResult(
            voice_bench.OllamaResidencyState.GPU_RESIDENT,
            "qwen3.5:2b resident",
            "sha256:abc123",
        ),
    )
    monkeypatch.setattr(preflight, "query_gpu_telemetry", lambda: {"available": True, "error": None, "gpus": []})
    monkeypatch.setattr(voice_bench, "query_system_memory_mb", lambda: (16000.0, 4000.0))
    # (peak_ws, current_ws, private_usage)
    monkeypatch.setattr(voice_bench, "query_process_memory_mb", lambda: (120.0, 80.0, 65.0))
    monkeypatch.setattr(preflight, "query_top_memory_consumers", lambda limit=5: [])
    monkeypatch.setattr(preflight, "is_process_elevated", lambda: False)
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"C:\\Windows\\System32\\{name}.exe")
    monkeypatch.setattr(preflight, "check_etw_provider_available", lambda p: (True, None))

    report = preflight.collect_step_b_preflight_report(manifest_path=manifest_path, corpus_dir=corpus_dir)
    assert report["repo_dirty"] is False
    assert report["gates"]["GATE-VOICE-05"]["current_python_ws_mib"] == 80.0
    assert report["gates"]["GATE-VOICE-05"]["current_python_private_mib"] == 65.0

    monkeypatch.setattr(voice_bench, "query_git_commit", lambda root=None: ("abc123", None))
    report_unknown = preflight.collect_step_b_preflight_report(manifest_path=manifest_path, corpus_dir=corpus_dir)
    assert report_unknown["repo_dirty"] is None
