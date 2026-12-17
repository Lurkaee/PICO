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


def _make_mock_sherpa_engine(
    tmp_path: object,
    *,
    create_ptr: int = 12345,
    sample_rate: int = 22050,
    n_samples: int = 441,
    generate_null: bool = False,
):
    import ctypes
    from pathlib import Path
    from types import SimpleNamespace

    from pico.perception.audio.sherpa_tts import SherpaOnnxTtsEngine

    rt = Path(str(tmp_path)) / "rt"
    rt.mkdir(exist_ok=True)
    (rt / "sherpa-onnx-c-api.dll").write_bytes(b"dll")
    mdl = Path(str(tmp_path)) / "model.onnx"
    lex = Path(str(tmp_path)) / "lex.txt"
    tok = Path(str(tmp_path)) / "tokens.txt"
    mdl.write_bytes(b"onnx")
    lex.write_text("pico p i k o\n", encoding="utf-8")
    tok.write_text("p 0\n", encoding="utf-8")

    samples_arr = (ctypes.c_float * max(1, n_samples))(*([0.25] * max(1, n_samples)))
    calls = {"destroyed_audio": 0, "destroyed_tts": 0, "generated": 0}

    class FakeLib:
        def __init__(self) -> None:
            def create(_cfg: object) -> int:
                return create_ptr

            def destroy_tts(_ptr: object) -> None:
                calls["destroyed_tts"] += 1

            def get_sr(_ptr: object) -> int:
                return sample_rate

            def get_spk(_ptr: object) -> int:
                return 1

            def generate(_tts: object, _text: bytes, _gcfg: object, cb: object, _arg: object) -> object:
                calls["generated"] += 1
                if cb:
                    cb(samples_arr, n_samples, 1.0, None)
                if generate_null:
                    return None
                return SimpleNamespace(
                    contents=SimpleNamespace(samples=samples_arr, n=n_samples, sample_rate=sample_rate)
                )

            def destroy_audio(_ptr: object) -> None:
                calls["destroyed_audio"] += 1

            self.SherpaOnnxCreateOfflineTts = create
            self.SherpaOnnxDestroyOfflineTts = destroy_tts
            self.SherpaOnnxOfflineTtsSampleRate = get_sr
            self.SherpaOnnxOfflineTtsNumSpeakers = get_spk
            self.SherpaOnnxOfflineTtsGenerateWithConfig = generate
            self.SherpaOnnxDestroyOfflineTtsGeneratedAudio = destroy_audio

    engine = SherpaOnnxTtsEngine(rt, mdl, lex, tok, cdll_loader=lambda _p: FakeLib())
    return engine, calls


def test_sherpa_onnx_tts_engine_validation_and_error_paths(tmp_path: object) -> None:
    import threading
    from pathlib import Path

    from pico.perception.audio.sherpa_tts import MAX_TTS_TEXT_CHARS, SherpaOnnxTtsEngine

    # Missing runtime / model fails closed
    with pytest.raises(ValidationError, match="Missing sherpa-onnx"):
        SherpaOnnxTtsEngine(Path(str(tmp_path)) / "missing", "m", "l", "t")

    # Model init failure (NULL pointer)
    with pytest.raises(ValidationError, match="SherpaOnnxCreateOfflineTts failed"):
        _make_mock_sherpa_engine(tmp_path, create_ptr=0)

    engine, calls = _make_mock_sherpa_engine(tmp_path)
    try:
        for bad_speed in (0.1, 2.5, float("nan"), float("inf")):
            with pytest.raises(ValidationError, match="speed"):
                engine.synthesize("hello", speed=bad_speed)
        with pytest.raises(ValidationError, match="speaker_id"):
            engine.synthesize("hello", speaker_id=-1)
        with pytest.raises(ValidationError, match="non-empty"):
            engine.synthesize("   ")
        with pytest.raises(ValidationError, match="exceeds maximum length"):
            engine.synthesize("a" * (MAX_TTS_TEXT_CHARS + 1))

        ev = threading.Event()
        ev.set()
        with pytest.raises(ValidationError, match="cancelled"):
            engine.synthesize("hello", cancel_event=ev)
    finally:
        engine.close()
    assert calls["destroyed_tts"] == 1

    # Native generation NULL
    null_engine, null_calls = _make_mock_sherpa_engine(tmp_path, generate_null=True)
    try:
        with pytest.raises(ValidationError, match="returned NULL"):
            null_engine.synthesize("hello")
    finally:
        null_engine.close()
    assert null_calls["destroyed_tts"] == 1

    # Empty output (n_samples == 0) still destroys generated audio
    empty_engine, empty_calls = _make_mock_sherpa_engine(tmp_path, n_samples=0)
    try:
        with pytest.raises(ValidationError, match="Invalid native TTS audio output"):
            empty_engine.synthesize("hello")
    finally:
        empty_engine.close()
    assert empty_calls["destroyed_audio"] == 1
    assert empty_calls["destroyed_tts"] == 1


@pytest.mark.anyio
async def test_sherpa_onnx_tts_adapter_seam_lifecycle_and_cancellation(tmp_path: object) -> None:
    import asyncio
    import io
    import threading
    import wave

    from pico.perception.audio.adapter import SherpaOnnxTextToSpeechAdapter

    engine, calls = _make_mock_sherpa_engine(tmp_path)
    adapter = SherpaOnnxTextToSpeechAdapter()
    try:
        wav_bytes, dur = await adapter._synthesize_with_engine(engine, "PICO RTF 0.15 on 2026-12-18 at 14:30.")
        assert dur == pytest.approx(441 / 22050.0)
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == 22050
            assert wf.getnframes() == 441

        # Mid-callback cancellation through adapter seam
        ev = threading.Event()
        ev.set()
        with pytest.raises(ValidationError, match="cancelled"):
            await adapter._synthesize_with_engine(engine, "Task approved.", cancel_event=ev)

        # Asyncio task cancellation signals cancel_event
        task = asyncio.create_task(engine.synthesize_async("Task approved."))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    finally:
        engine.close()
    assert calls["destroyed_audio"] == 1
    assert calls["destroyed_tts"] == 1


def test_sherpa_text_normalization_and_clause_splitting() -> None:
    from pico.perception.audio.sherpa_tts import normalize_tts_text, split_tts_clauses

    norm = normalize_tts_text("PICO RTF 0.15 on 2026-12-18 at 14:30: 16,000 Hz, real-time.")
    assert "PICO" in norm
    assert "R T F" in norm
    assert "zero point one five" in norm
    assert "December eighteen, two thousand twenty six" in norm
    assert "fourteen thirty" in norm
    assert "sixteen thousand hertz" in norm
    assert "real time" in norm

    clauses = split_tts_clauses("First clause is here, and second clause follows. Third sentence!", max_clause_chars=40)
    assert len(clauses) >= 2


def test_sherpa_onnx_windows_real_integration() -> None:
    import io
    import os
    import wave
    from pathlib import Path

    from pico.perception.audio.sherpa_tts import SherpaOnnxTtsEngine

    proto_dir = Path(os.environ.get("TEMP", "")) / "PICO-P11-3-sherpa-prototype"
    lib_dir = proto_dir / "runtime" / "sherpa-onnx-v2.0.4-win-x64-shared-MT-Release" / "lib"
    mdl_dir = proto_dir / "models" / "vits-piper-en_US-lessac-medium"
    if not (lib_dir / "sherpa-onnx-c-api.dll").is_file() or not (mdl_dir / "en_US-lessac-medium.onnx").is_file():
        pytest.skip("Staged sherpa-onnx TEMP prototype assets not present on this host")

    # Repeated init/destroy and real neural TTS synthesis
    for _ in range(2):
        with SherpaOnnxTtsEngine(
            runtime_dir=lib_dir,
            model_path=mdl_dir / "en_US-lessac-medium.onnx",
            lexicon_path=mdl_dir / "lexicon-en-us.txt",
            tokens_path=mdl_dir / "tokens.txt",
        ) as engine:
            res = engine.synthesize("PICO RTF 0.15 on 2026-12-18 at 14:30, real-time.")
            assert res.duration_seconds > 1.0
            assert res.sample_rate == 22050
            assert res.n_samples > 22050
            assert "R T F" in res.normalized_text
            with wave.open(io.BytesIO(res.wav_bytes), "rb") as wf:
                assert wf.getnchannels() == 1
                assert wf.getsampwidth() == 2
                assert wf.getframerate() == 22050
                assert wf.getnframes() == res.n_samples


@pytest.mark.anyio
async def test_sherpa_streaming_backpressure_cancellation_and_oov(tmp_path: object) -> None:
    from pico.perception.audio.sherpa_tts import find_lexicon_oov_tokens, normalize_tts_text

    # OOV detection catches unknown words while normalized prompts have zero OOV
    lex_words = {"task", "approved", "pico", "is", "ready", "to", "assist", "you"}
    assert find_lexicon_oov_tokens(normalize_tts_text("PICO is ready to assist you."), lex_words) == []
    assert find_lexicon_oov_tokens("PICO xyzzytoken approved", lex_words) == ["xyzzytoken"]

    engine, calls = _make_mock_sherpa_engine(tmp_path, n_samples=441)
    try:
        chunks = []
        async for ch in engine.synthesize_stream_async(
            "First clause here, and second clause follows. Third sentence!",
            max_clause_chars=30,
            max_queue_size=1,
        ):
            chunks.append(ch)
            assert ch.consumer_available_ms >= ch.native_callback_ms
            assert len(ch.pcm16_bytes) == 441 * 2
        assert len(chunks) >= 2
        assert calls["destroyed_audio"] == len(chunks)

        # Early consumer break (aclose) stops worker cleanly
        stream = engine.synthesize_stream_async(
            "First clause here. Second clause here. Third clause here.",
            max_clause_chars=25,
            max_queue_size=1,
        )
        first = await anext(stream)
        assert first.chunk_index == 0
        await stream.aclose()
    finally:
        engine.close()
    assert calls["destroyed_tts"] == 1


@pytest.mark.anyio
async def test_sherpa_onnx_ljspeech_windows_streaming_integration() -> None:
    import os
    from pathlib import Path

    from pico.perception.audio.sherpa_tts import SherpaOnnxTtsEngine

    proto_dir = Path(os.environ.get("TEMP", "")) / "PICO-P11-3-sherpa-prototype"
    lib_dir = proto_dir / "runtime" / "sherpa-onnx-v2.0.4-win-x64-shared-MT-Release" / "lib"
    lex = proto_dir / "models" / "vits-piper-en_US-lessac-medium" / "lexicon-en-us.txt"
    ljs_dir = proto_dir / "alt-models" / "vits-icefall-en_US-ljspeech-medium"
    if not (lib_dir / "sherpa-onnx-c-api.dll").is_file() or not (ljs_dir / "model.onnx").is_file() or not lex.is_file():
        pytest.skip("Staged sherpa-onnx LJSpeech TEMP prototype assets not present on this host")

    with SherpaOnnxTtsEngine(
        runtime_dir=lib_dir,
        model_path=ljs_dir / "model.onnx",
        lexicon_path=lex,
        tokens_path=ljs_dir / "tokens.txt",
        num_threads=4,
    ) as engine:
        chunks = []
        async for ch in engine.synthesize_stream_async(
            "We verified the database migrations, enabled foreign key constraints, "
            "and confirmed that the memory service cleans up expired working memories automatically.",
            max_clause_chars=90,
            max_queue_size=4,
        ):
            chunks.append(ch)
        assert len(chunks) >= 2
        assert sum(c.duration_seconds for c in chunks) > 5.0
        assert chunks[0].consumer_available_ms < 500.0
