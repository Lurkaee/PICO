import base64
import struct

import pytest

from pico.core.errors import AuthorizationError, ValidationError
from pico.perception.audio.adapter import (
    AudioSessionManager,
    LocalTextToSpeechAdapter,
    LocalWhisperSpeechToTextAdapter,
    MockSpeechToTextAdapter,
    MockTextToSpeechAdapter,
)
from pico.perception.contracts import AudioCaptureState, Modality


def make_valid_wav_bytes(duration_sec: float = 0.2, sample_rate: int = 16000) -> bytes:
    block_align = 2
    byte_rate = sample_rate * block_align
    num_samples = int(duration_sec * sample_rate)
    data_size = num_samples * block_align
    riff_size = 36 + data_size
    buf = bytearray()
    buf.extend(b"RIFF")
    buf.extend(struct.pack("<I", riff_size))
    buf.extend(b"WAVE")
    buf.extend(b"fmt ")
    buf.extend(struct.pack("<I", 16))
    buf.extend(struct.pack("<H", 1))
    buf.extend(struct.pack("<H", 1))
    buf.extend(struct.pack("<I", sample_rate))
    buf.extend(struct.pack("<I", byte_rate))
    buf.extend(struct.pack("<H", block_align))
    buf.extend(struct.pack("<H", 16))
    buf.extend(b"data")
    buf.extend(struct.pack("<I", data_size))
    buf.extend(b"\x00" * data_size)
    return bytes(buf)


@pytest.mark.anyio
async def test_audio_session_lifecycle_push_to_talk() -> None:
    stt = MockSpeechToTextAdapter(default_transcription="Hello PICO transcribe test")
    manager = AudioSessionManager(stt_adapter=stt)

    # 1. Capture defaults to not active
    status = manager.get_status()
    assert status["microphone_active"] is False
    assert status["active_sessions_count"] == 0

    # 2. Starting without consent must fail closed with AuthorizationError
    with pytest.raises(AuthorizationError):
        manager.start_session(user_consent=False)

    # 3. Explicit consent starts push-to-talk session
    start_res = manager.start_session(user_consent=True, source_device="mic:headset")
    assert start_res.microphone_active is False  # Honest reporting: physical mic driver is not active
    assert start_res.state == AudioCaptureState.CAPTURING
    session_id = start_res.session_id

    # Verify status reflects active session count and honest physical microphone inactivity
    assert manager.get_status()["active_sessions_count"] == 1
    assert manager.get_status()["microphone_active"] is False

    # 4. Stop session with mock audio payload
    audio_data = make_valid_wav_bytes(duration_sec=0.2)
    audio_b64 = base64.b64encode(audio_data).decode("ascii")
    stop_res, event = await manager.stop_session(
        session_id=session_id,
        audio_base64=audio_b64,
        audio_format="wav",
    )
    assert stop_res.state == AudioCaptureState.COMPLETED
    assert stop_res.transcription == "Hello PICO transcribe test"
    assert stop_res.confidence >= 0.9
    assert stop_res.data_classification == "INTERNAL"

    # Event contract checks
    assert event.modality == Modality.AUDIO
    assert event.event_type == "speech_transcribed"
    assert event.raw_payload_scrubbed is True
    assert "transcription" in event.structured_data
    # Invariant: Raw audio bytes are NEVER stored in event object
    assert "audio_bytes" not in event.structured_data

    # Microphone is now inactive
    assert manager.get_status()["microphone_active"] is False


@pytest.mark.anyio
async def test_audio_session_cancellation() -> None:
    manager = AudioSessionManager()
    start_res = manager.start_session(user_consent=True)
    session_id = start_res.session_id

    cancel_res = manager.cancel_session(session_id)
    assert cancel_res.state == AudioCaptureState.CANCELLED
    assert cancel_res.microphone_active is False
    assert manager.get_status()["microphone_active"] is False


@pytest.mark.anyio
async def test_audio_oversized_payload_rejected() -> None:
    manager = AudioSessionManager()
    start_res = manager.start_session(user_consent=True)
    session_id = start_res.session_id

    # Create oversized payload exceeding 10MB limit
    oversized = b"0" * (10 * 1024 * 1024 + 1024)
    oversized_b64 = base64.b64encode(oversized).decode("ascii")

    with pytest.raises(ValidationError) as exc_info:
        await manager.stop_session(session_id=session_id, audio_base64=oversized_b64)
    assert "exceeds limit" in str(exc_info.value)


@pytest.mark.anyio
async def test_audio_honest_local_runtime_availability() -> None:
    whisper_adapter = LocalWhisperSpeechToTextAdapter()
    tts_adapter = LocalTextToSpeechAdapter()

    # In our minimal environment without openai-whisper or pyttsx3 installed:
    # Availability must report False honestly and fail closed without silent cloud fallback
    assert whisper_adapter.is_available() is False
    assert "unavailable" in whisper_adapter.get_provider_name()

    assert tts_adapter.is_available() is False
    assert "unavailable" in tts_adapter.get_provider_name()

    # Attempting to transcribe on unavailable local adapter must fail closed
    with pytest.raises(ValidationError) as exc:
        await whisper_adapter.transcribe(b"dummy")
    assert "unavailable" in str(exc.value).lower()


@pytest.mark.anyio
async def test_audio_synthesis_with_mock_adapter() -> None:
    manager = AudioSessionManager(tts_adapter=MockTextToSpeechAdapter())
    res = await manager.synthesize_speech("PICO system online.")
    assert res.audio_base64 is not None
    assert res.duration_seconds > 0
    assert res.synthesizer_provider == "mock_tts"


@pytest.mark.anyio
async def test_sherpa_onnx_tts_adapter_disabled_by_default_even_with_files(tmp_path: object) -> None:
    from pathlib import Path

    from pico.perception.audio.adapter import SherpaOnnxTextToSpeechAdapter

    rt = Path(str(tmp_path)) / "rt"
    rt.mkdir()
    (rt / "sherpa-onnx-c-api.dll").write_bytes(b"dll")
    mdl = Path(str(tmp_path)) / "model.onnx"
    lex = Path(str(tmp_path)) / "lex.txt"
    tok = Path(str(tmp_path)) / "tokens.txt"
    mdl.write_bytes(b"onnx")
    lex.write_text("pico p i k o\n", encoding="utf-8")
    tok.write_text("p 0\n", encoding="utf-8")

    adapter = SherpaOnnxTextToSpeechAdapter(
        runtime_dir=str(rt),
        model_path=str(mdl),
        lexicon_path=str(lex),
        tokens_path=str(tok),
    )
    assert adapter.is_available() is False
    assert "unavailable" in adapter.get_provider_name()
    with pytest.raises(ValidationError, match="unavailable"):
        await adapter.synthesize("Hello PICO")


@pytest.mark.anyio
async def test_sherpa_onnx_tts_adapter_input_bounds_and_precancel(tmp_path: object) -> None:
    import threading
    from pathlib import Path

    from pico.perception.audio.adapter import MAX_TTS_TEXT_CHARS, SherpaOnnxTextToSpeechAdapter

    rt = Path(str(tmp_path)) / "rt"
    rt.mkdir()
    (rt / "sherpa-onnx-c-api.dll").write_bytes(b"dll")
    mdl = Path(str(tmp_path)) / "model.onnx"
    lex = Path(str(tmp_path)) / "lex.txt"
    tok = Path(str(tmp_path)) / "tokens.txt"
    mdl.write_bytes(b"onnx")
    lex.write_text("a\n", encoding="utf-8")
    tok.write_text("a 0\n", encoding="utf-8")

    adapter = SherpaOnnxTextToSpeechAdapter(
        runtime_dir=str(rt),
        model_path=str(mdl),
        lexicon_path=str(lex),
        tokens_path=str(tok),
        enabled=True,
    )
    assert adapter.is_available() is True

    with pytest.raises(ValidationError, match="non-empty"):
        await adapter.synthesize("   ")
    with pytest.raises(ValidationError, match="exceeds maximum length"):
        await adapter.synthesize("a" * (MAX_TTS_TEXT_CHARS + 1))
    with pytest.raises(ValidationError, match="speed"):
        await adapter.synthesize("hello", speed=3.0)

    ev = threading.Event()
    ev.set()
    with pytest.raises(ValidationError, match="cancelled"):
        await adapter.synthesize("hello", cancel_event=ev)


@pytest.mark.anyio
async def test_sherpa_onnx_tts_adapter_mocked_lifecycle_cleanup_and_cancel(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    import io
    import threading
    import wave
    from pathlib import Path
    from types import SimpleNamespace

    from pico.perception.audio.adapter import SherpaOnnxTextToSpeechAdapter

    rt = Path(str(tmp_path)) / "rt"
    rt.mkdir()
    (rt / "sherpa-onnx-c-api.dll").write_bytes(b"dll")
    mdl = Path(str(tmp_path)) / "model.onnx"
    lex = Path(str(tmp_path)) / "lex.txt"
    tok = Path(str(tmp_path)) / "tokens.txt"
    mdl.write_bytes(b"onnx")
    lex.write_text("a\n", encoding="utf-8")
    tok.write_text("a 0\n", encoding="utf-8")

    destroyed_audio: list[object] = []
    destroyed_tts: list[object] = []

    class FakeLib:
        def SherpaOnnxDestroyOfflineTtsGeneratedAudio(self, p: object) -> None:
            destroyed_audio.append(p)

        def SherpaOnnxDestroyOfflineTts(self, p: object) -> None:
            destroyed_tts.append(p)

    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: FakeLib())

    samples_arr = (ctypes.c_float * 441)(*([0.25] * 441))

    class StubSherpaAdapter(SherpaOnnxTextToSpeechAdapter):
        def _create_tts_handle(self, lib: object, ctypes_mod: object) -> object:
            return "fake_tts_handle"

        def _generate_audio(
            self, lib: object, ctypes_mod: object, tts_ptr: object, text: str, sid: int, speed: float, cb: object
        ) -> object:
            cb_res = cb(samples_arr, 441, 1.0, None)
            if cb_res == 0:
                return None
            return SimpleNamespace(contents=SimpleNamespace(samples=samples_arr, n=441, sample_rate=22050))

    adapter = StubSherpaAdapter(
        runtime_dir=str(rt),
        model_path=str(mdl),
        lexicon_path=str(lex),
        tokens_path=str(tok),
        enabled=True,
    )
    wav_bytes, dur = await adapter.synthesize("Task approved.")
    assert dur == pytest.approx(441 / 22050.0)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 22050
        assert wf.getnframes() == 441
    assert len(destroyed_audio) == 1
    assert len(destroyed_tts) == 1

    # Mid-callback cancellation still destroys TTS handle and raises ValidationError
    ev = threading.Event()

    class CancellingAdapter(StubSherpaAdapter):
        def _generate_audio(
            self, lib: object, ctypes_mod: object, tts_ptr: object, text: str, sid: int, speed: float, cb: object
        ) -> object:
            ev.set()
            return super()._generate_audio(lib, ctypes_mod, tts_ptr, text, sid, speed, cb)

    cancel_adapter = CancellingAdapter(
        runtime_dir=str(rt),
        model_path=str(mdl),
        lexicon_path=str(lex),
        tokens_path=str(tok),
        enabled=True,
    )
    with pytest.raises(ValidationError, match="cancelled"):
        await cancel_adapter.synthesize("Task approved.", cancel_event=ev)
    assert len(destroyed_tts) == 2
