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
    if (
        not (lib_dir / "sherpa-onnx-c-api.dll").is_file()
        or not (mdl_dir / "en_US-lessac-medium.onnx").is_file()
        or not (mdl_dir / "lexicon-en-us.txt").is_file()
        or not (mdl_dir / "tokens.txt").is_file()
    ):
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
    lex = proto_dir / "shared-assets" / "lexicon-en-us.txt"
    ljs_dir = proto_dir / "alt-models" / "vits-icefall-en_US-ljspeech-medium"
    if (
        not (lib_dir / "sherpa-onnx-c-api.dll").is_file()
        or not (ljs_dir / "model.onnx").is_file()
        or not (ljs_dir / "tokens.txt").is_file()
        or not lex.is_file()
    ):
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


@pytest.mark.anyio
async def test_sherpa_streaming_multi_callback_single_clause_and_copy_lifetime(tmp_path: object) -> None:
    import ctypes
    from pathlib import Path

    from pico.perception.audio.sherpa_tts import (
        SherpaOnnxGeneratedAudio,
        SherpaOnnxTtsEngine,
    )

    root = Path(str(tmp_path))
    (root / "sherpa-onnx-c-api.dll").write_bytes(b"dll")
    for name in ("m.onnx", "lex.txt", "tok.txt"):
        (root / name).write_bytes(b"x")

    audio_buf = (ctypes.c_float * 4)(0.25, 0.25, 0.25, 0.25)
    audio_struct = SherpaOnnxGeneratedAudio(samples=audio_buf, n=4, sample_rate=22050)
    destroyed = {"audio": 0, "tts": 0}

    class _Fn:
        def __init__(self, fn: object) -> None:
            self._fn = fn
            self.argtypes: list[object] = []
            self.restype: object = None

        def __call__(self, *args: object) -> object:
            return self._fn(*args)  # type: ignore[operator]

    def _gen(_tts: object, _text: bytes, _gcfg: object, cb: object, _arg: object) -> object:
        # Fire callback 3 times within a SINGLE clause and mutate native buffer after each return
        for val in (0.1, 0.2, 0.3):
            cb_buf = (ctypes.c_float * 3)(val, val, val)
            assert cb(cb_buf, 3, 0.33, None) == 1  # type: ignore[operator]
            for idx in range(3):
                cb_buf[idx] = -0.99
        return ctypes.pointer(audio_struct)

    from types import SimpleNamespace

    fake_lib = SimpleNamespace(
        SherpaOnnxCreateOfflineTts=_Fn(lambda _cfg: 101),
        SherpaOnnxDestroyOfflineTts=_Fn(lambda _ptr: destroyed.__setitem__("tts", destroyed["tts"] + 1)),
        SherpaOnnxOfflineTtsSampleRate=_Fn(lambda _ptr: 22050),
        SherpaOnnxOfflineTtsNumSpeakers=_Fn(lambda _ptr: 1),
        SherpaOnnxOfflineTtsGenerateWithConfig=_Fn(_gen),
        SherpaOnnxDestroyOfflineTtsGeneratedAudio=_Fn(
            lambda _ptr: destroyed.__setitem__("audio", destroyed["audio"] + 1)
        ),
    )

    engine = SherpaOnnxTtsEngine(
        runtime_dir=root,
        model_path=root / "m.onnx",
        lexicon_path=root / "lex.txt",
        tokens_path=root / "tok.txt",
        cdll_loader=lambda _p: fake_lib,
    )
    try:
        chunks = [ch async for ch in engine.synthesize_stream_async("Single clause.", max_clause_chars=90)]
        assert [c.chunk_index for c in chunks] == [0, 1, 2]
        assert sum(c.n_samples for c in chunks) == 9
        # Verify samples were copied before native buffer mutation (-0.99 would yield negative int16)
        import struct

        for ch in chunks:
            vals = struct.unpack(f"<{ch.n_samples}h", ch.pcm16_bytes)
            assert all(v > 0 for v in vals)
    finally:
        engine.close()
    assert destroyed == {"audio": 1, "tts": 1}


@pytest.mark.anyio
async def test_sherpa_streaming_cancellation_reusable_event_close_and_validation(tmp_path: object) -> None:
    import asyncio
    import threading

    from pico.core.errors import ValidationError
    from pico.perception.audio.adapter import SherpaOnnxTextToSpeechAdapter

    engine, calls = _make_mock_sherpa_engine(tmp_path, n_samples=220)
    adapter = SherpaOnnxTextToSpeechAdapter()
    try:
        # Invalid voice_id / speaker_id / speed / queue / clause / NUL checks
        for bad_voice in ("abc", "-1", "²", True):
            with pytest.raises(ValidationError):
                await adapter._synthesize_with_engine(engine, "Hello.", voice_id=bad_voice)  # type: ignore[arg-type]
        with pytest.raises(ValidationError, match="out of range"):
            engine.synthesize("Hello.", speaker_id=1)
        with pytest.raises(ValidationError):
            engine.synthesize("Hello.", speed=10**400)
        with pytest.raises(ValidationError, match="NUL"):
            engine.synthesize("Hello\x00world.")
        with pytest.raises(ValidationError, match="max_clause_chars"):
            async for _ in engine.synthesize_stream_async("Hello.", max_clause_chars=0):
                pass
        with pytest.raises(ValidationError, match="max_queue_size"):
            async for _ in engine.synthesize_stream_async("Hello.", max_queue_size=True):  # type: ignore[arg-type]
                pass

        # Reusable caller cancel_event is NOT set on normal completion
        reusable_ev = threading.Event()
        first_run = [ch async for ch in engine.synthesize_stream_async("First.", cancel_event=reusable_ev)]
        assert len(first_run) == 1
        assert not reusable_ev.is_set()
        second_run = [ch async for ch in engine.synthesize_stream_async("Second.", cancel_event=reusable_ev)]
        assert len(second_run) == 1
        assert not reusable_ev.is_set()

        # Pre-set cancel_event rejects before synthesis
        pre_ev = threading.Event()
        pre_ev.set()
        with pytest.raises(ValidationError, match="cancelled before execution"):
            async for _ in engine.synthesize_stream_async("Hello.", cancel_event=pre_ev):
                pass

        # Mid-stream external cancellation reports cancellation rather than clean completion
        mid_ev = threading.Event()
        with pytest.raises(ValidationError, match="cancelled"):
            async for _ch in engine.synthesize_stream_async(
                "First clause here. Second clause here. Third clause here.",
                max_clause_chars=20,
                max_queue_size=1,
                cancel_event=mid_ev,
            ):
                mid_ev.set()

        # Closing engine while stream is open does not deadlock on the event loop
        stream = engine.synthesize_stream_async(
            "First clause here. Second clause here. Third clause here.",
            max_clause_chars=20,
            max_queue_size=1,
        )
        _ = await anext(stream)
        await asyncio.wait_for(asyncio.to_thread(engine.close), timeout=2.0)
        await stream.aclose()
    finally:
        engine.close()
    assert calls["destroyed_tts"] == 1


def test_sherpa_text_normalization_edge_cases() -> None:
    from pico.core.errors import ValidationError
    from pico.perception.audio.sherpa_tts import normalize_tts_text

    # Impossible dates left unchanged
    assert normalize_tts_text("Check 2026-02-31 and 2026-02-29 and 2026-04-31.") == (
        "Check 2026-02-31 and 2026-02-29 and 2026-04-31."
    )
    assert "February twenty nine, two thousand twenty four" in normalize_tts_text("Leap 2024-02-29.")

    # Valid & invalid 12h / 24h times
    assert normalize_tts_text("9:05 AM and 12:00 pm") == "nine oh five A M and twelve o clock P M"
    assert normalize_tts_text("00:05 and 23:59") == "zero oh five and twenty three fifty nine"
    assert normalize_tts_text("13:30 PM and 0:15 AM and 24:00 and 12:60") == (
        "13:30 PM and 0:15 AM and 24:00 and 12:60"
    )

    # Negative numbers, large numbers > 999,999,999, commas, decimals
    assert normalize_tts_text("-42 and -3.14 and -1,234") == (
        "minus forty two and minus three point one four and minus one thousand two hundred thirty four"
    )
    assert normalize_tts_text("1000000000") == "one zero zero zero zero zero zero zero zero zero"
    assert normalize_tts_text("1,234,567 and 0.05") == (
        "one million two hundred thirty four thousand five hundred sixty seven and zero point zero five"
    )

    # Acronyms (case-sensitive), hyphenated technical terms, Unicode punctuation
    assert normalize_tts_text("API vs api vs Api, UTF-8, real-time\u2014\u2018ok\u2019") == (
        "A P I vs api vs Api, UTF eight, real time, 'ok'"
    )

    # Reject NUL and invalid surrogates
    with pytest.raises(ValidationError, match="NUL"):
        normalize_tts_text("bad\x00text")
    with pytest.raises(ValidationError, match="surrogates"):
        normalize_tts_text("bad\ud800text")

    # Mixed-case invalid AM/PM hours remain unchanged
    assert normalize_tts_text("13:30 Am and 13:30 Pm") == "13:30 Am and 13:30 Pm"

    # Sentence-ending periods do not block number expansion
    assert normalize_tts_text("Pay 42. Pay 3.14. Pay 1,234.") == (
        "Pay forty two. Pay three point one four. Pay one thousand two hundred thirty four."
    )


@pytest.mark.anyio
async def test_sherpa_streaming_asyncio_task_cancel_barriers_and_close_error(tmp_path: object) -> None:
    import asyncio
    import ctypes
    import threading
    from pathlib import Path
    from types import SimpleNamespace

    from pico.core.errors import ValidationError
    from pico.perception.audio.sherpa_tts import (
        SherpaOnnxGeneratedAudio,
        SherpaOnnxTtsEngine,
    )

    root = Path(str(tmp_path))
    (root / "sherpa-onnx-c-api.dll").write_bytes(b"dll")
    for name in ("m.onnx", "lex.txt", "tok.txt"):
        (root / name).write_bytes(b"x")

    audio_buf = (ctypes.c_float * 4)(0.2, 0.2, 0.2, 0.2)
    audio_struct = SherpaOnnxGeneratedAudio(samples=audio_buf, n=4, sample_rate=22050)
    entered_gen = threading.Event()
    second_clause_entered = threading.Event()
    allow_finish = threading.Event()
    state = {"calls": 0, "destroyed_audio": 0, "destroyed_tts": 0}

    class _Fn:
        def __init__(self, fn: object) -> None:
            self._fn = fn
            self.argtypes: list[object] = []
            self.restype: object = None

        def __call__(self, *args: object) -> object:
            return self._fn(*args)  # type: ignore[operator]

    def _gen(_tts: object, _text: bytes, _gcfg: object, cb: object, _arg: object) -> object:
        state["calls"] += 1
        call_no = state["calls"]
        if call_no == 1:
            entered_gen.set()
            # Poll callback until caller cancels or allows finish
            for _ in range(100):
                if allow_finish.is_set():
                    break
                if cb(audio_buf, 4, 0.5, None) == 0:  # type: ignore[operator]
                    break
                threading.Event().wait(0.01)
            return ctypes.pointer(audio_struct)
        if call_no == 2:
            # First chunk of second stream completes immediately, second clause blocks on barrier
            cb(audio_buf, 4, 1.0, None)  # type: ignore[operator]
            return ctypes.pointer(audio_struct)
        second_clause_entered.set()
        for _ in range(100):
            if allow_finish.is_set():
                break
            if cb(audio_buf, 4, 0.5, None) == 0:  # type: ignore[operator]
                break
            threading.Event().wait(0.01)
        return ctypes.pointer(audio_struct)

    fake_lib = SimpleNamespace(
        SherpaOnnxCreateOfflineTts=_Fn(lambda _cfg: 777),
        SherpaOnnxDestroyOfflineTts=_Fn(lambda _ptr: state.__setitem__("destroyed_tts", state["destroyed_tts"] + 1)),
        SherpaOnnxOfflineTtsSampleRate=_Fn(lambda _ptr: 22050),
        SherpaOnnxOfflineTtsNumSpeakers=_Fn(lambda _ptr: 1),
        SherpaOnnxOfflineTtsGenerateWithConfig=_Fn(_gen),
        SherpaOnnxDestroyOfflineTtsGeneratedAudio=_Fn(
            lambda _ptr: state.__setitem__("destroyed_audio", state["destroyed_audio"] + 1)
        ),
    )

    engine = SherpaOnnxTtsEngine(
        runtime_dir=root,
        model_path=root / "m.onnx",
        lexicon_path=root / "lex.txt",
        tokens_path=root / "tok.txt",
        cdll_loader=lambda _p: fake_lib,
    )
    try:
        # 1. Input limit checks raw text, not expanded output ("API " * 700 is 2,799 raw -> 4,199 normalized)
        assert len(engine._validate_synthesis_params("API " * 700, speaker_id=0, speed=1.0)) > 4096

        # 2. Barrier-synchronized asyncio.Task.cancel() during active native generation
        async def _consume_all() -> list[object]:
            return [ch async for ch in engine.synthesize_stream_async("First clause.", max_clause_chars=90)]

        task1 = asyncio.create_task(_consume_all())
        await asyncio.to_thread(entered_gen.wait, 2.0)
        assert entered_gen.is_set()
        task1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task1, timeout=2.0)
        assert state["destroyed_audio"] == 1
        assert engine._lock.acquire(blocking=False)
        engine._lock.release()

        # 3. Barrier-synchronized asyncio.Task.cancel() after receiving first chunk
        got_first = asyncio.Event()

        async def _consume_after_first() -> None:
            async for ch in engine.synthesize_stream_async(
                "First clause here. Second clause here.", max_clause_chars=20, max_queue_size=1
            ):
                if ch.chunk_index == 0:
                    got_first.set()

        task2 = asyncio.create_task(_consume_after_first())
        await asyncio.wait_for(got_first.wait(), timeout=2.0)
        await asyncio.to_thread(second_clause_entered.wait, 2.0)
        assert second_clause_entered.is_set()
        task2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task2, timeout=2.0)
        assert state["destroyed_audio"] == 3
        assert engine._lock.acquire(blocking=False)
        engine._lock.release()

        # 4. Cancellable native-lock admission: cancelled waiter exits even while lock is held externally
        engine._lock.acquire()
        try:
            cancel_ev = threading.Event()

            async def _wait_on_lock() -> None:
                async for _ in engine.synthesize_stream_async("Blocked.", cancel_event=cancel_ev):
                    pass

            task3 = asyncio.create_task(_wait_on_lock())
            await asyncio.sleep(0.05)
            cancel_ev.set()
            with pytest.raises(ValidationError, match="cancelled"):
                await asyncio.wait_for(task3, timeout=1.0)
        finally:
            engine._lock.release()

        # 5. Closing engine during active stream raises ValidationError instead of StopAsyncIteration
        state["calls"] = 1
        allow_finish.clear()
        second_clause_entered.clear()

        async def _drain_until_closed() -> None:
            async for ch in engine.synthesize_stream_async(
                "First clause here. Second clause here.", max_clause_chars=20, max_queue_size=1
            ):
                if ch.chunk_index == 0:
                    await asyncio.to_thread(second_clause_entered.wait, 2.0)
                    await asyncio.to_thread(engine.close)

        with pytest.raises(ValidationError, match="closed during streaming synthesis"):
            await asyncio.wait_for(_drain_until_closed(), timeout=2.0)
    finally:
        allow_finish.set()
        engine.close()
    assert state["destroyed_tts"] == 1


@pytest.mark.anyio
async def test_sherpa_stream_close_after_generation_completes_normally(tmp_path: object) -> None:
    """Closing engine after worker cleans up, releases lock, and schedules sentinel preserves normal exhaustion."""
    import asyncio
    import ctypes
    import threading
    from pathlib import Path
    from types import SimpleNamespace

    from pico.perception.audio.sherpa_tts import SherpaOnnxGeneratedAudio, SherpaOnnxTtsEngine

    root = Path(str(tmp_path))
    (root / "sherpa-onnx-c-api.dll").write_bytes(b"dll")
    for name in ("m.onnx", "lex.txt", "tok.txt"):
        (root / name).write_bytes(b"x")

    audio_buf = (ctypes.c_float * 4)(0.1, 0.2, 0.1, 0.2)
    audio_struct = SherpaOnnxGeneratedAudio(samples=audio_buf, n=4, sample_rate=22050)
    sentinel_scheduled = threading.Event()
    destroyed = {"audio": 0, "tts": 0}
    scheduled_exceptions: list[object] = []

    class _Fn:
        def __init__(self, fn: object) -> None:
            self._fn = fn
            self.argtypes: list[object] = []
            self.restype: object = None

        def __call__(self, *args: object) -> object:
            return self._fn(*args)  # type: ignore[operator]

    def _gen(_tts: object, _text: bytes, _gcfg: object, cb: object, _arg: object) -> object:
        cb(audio_buf, 4, 1.0, None)  # type: ignore[operator]
        return ctypes.pointer(audio_struct)

    fake_lib = SimpleNamespace(
        SherpaOnnxCreateOfflineTts=_Fn(lambda _cfg: 303),
        SherpaOnnxDestroyOfflineTts=_Fn(lambda _ptr: destroyed.__setitem__("tts", destroyed["tts"] + 1)),
        SherpaOnnxOfflineTtsSampleRate=_Fn(lambda _ptr: 22050),
        SherpaOnnxOfflineTtsNumSpeakers=_Fn(lambda _ptr: 1),
        SherpaOnnxOfflineTtsGenerateWithConfig=_Fn(_gen),
        SherpaOnnxDestroyOfflineTtsGeneratedAudio=_Fn(
            lambda _ptr: destroyed.__setitem__("audio", destroyed["audio"] + 1)
        ),
    )

    engine = SherpaOnnxTtsEngine(
        runtime_dir=root,
        model_path=root / "m.onnx",
        lexicon_path=root / "lex.txt",
        tokens_path=root / "tok.txt",
        cdll_loader=lambda _p: fake_lib,
    )
    loop = asyncio.get_running_loop()
    orig_call_soon = loop.call_soon_threadsafe

    def _intercept_call_soon(callback: object, *args: object, **kwargs: object) -> object:
        is_sentinel = False
        if getattr(callback, "__name__", "") == "put_nowait" and len(args) == 1:
            if isinstance(args[0], Exception):
                scheduled_exceptions.append(args[0])
            elif args[0] is None:
                is_sentinel = True
        handle = orig_call_soon(callback, *args, **kwargs)  # type: ignore[arg-type]
        if is_sentinel:
            sentinel_scheduled.set()
        return handle

    loop.call_soon_threadsafe = _intercept_call_soon  # type: ignore[method-assign]
    try:
        stream = engine.synthesize_stream_async("Single clause.", max_clause_chars=90, max_queue_size=4)
        first = await anext(stream)
        assert first.chunk_index == 0
        # Barrier proves worker destroyed audio, released lock, decided normal completion, and scheduled None sentinel
        await asyncio.to_thread(sentinel_scheduled.wait, 2.0)
        assert sentinel_scheduled.is_set()
        assert destroyed["audio"] == 1
        assert scheduled_exceptions == []
        assert engine._lock.acquire(blocking=False)
        engine._lock.release()
        # Close engine BEFORE consumer finishes iterating past chunk 0 (stream still registered)
        await asyncio.wait_for(asyncio.to_thread(engine.close), timeout=2.0)
        # Consumer must see normal exhaustion (StopAsyncIteration), NOT ValidationError
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    finally:
        loop.call_soon_threadsafe = orig_call_soon  # type: ignore[method-assign]
        engine.close()
    assert destroyed == {"audio": 1, "tts": 1}


@pytest.mark.anyio
async def test_sherpa_synthesize_async_concurrent_shared_event_group_cancel(tmp_path: object) -> None:
    """Explicit shared cancel_event.set() cancels both concurrent synthesize_async operations cleanly."""
    import asyncio
    import ctypes
    import threading
    from pathlib import Path
    from types import SimpleNamespace

    from pico.core.errors import ValidationError
    from pico.perception.audio.sherpa_tts import SherpaOnnxGeneratedAudio, SherpaOnnxTtsEngine

    root = Path(str(tmp_path))
    (root / "sherpa-onnx-c-api.dll").write_bytes(b"dll")
    for name in ("m.onnx", "lex.txt", "tok.txt"):
        (root / name).write_bytes(b"x")

    audio_buf = (ctypes.c_float * 4)(0.1, 0.2, 0.1, 0.2)
    audio_struct = SherpaOnnxGeneratedAudio(samples=audio_buf, n=4, sample_rate=22050)
    op1_in_native = threading.Event()
    op2_entered = threading.Event()
    destroyed = {"audio": 0, "tts": 0}

    class _Fn:
        def __init__(self, fn: object) -> None:
            self._fn = fn
            self.argtypes: list[object] = []
            self.restype: object = None

        def __call__(self, *args: object) -> object:
            return self._fn(*args)  # type: ignore[operator]

    def _gen(_tts: object, _text: bytes, _gcfg: object, cb: object, _arg: object) -> object:
        op1_in_native.set()
        for _ in range(100):
            if cb(audio_buf, 4, 0.5, None) == 0:  # type: ignore[operator]
                break
            threading.Event().wait(0.01)
        return ctypes.pointer(audio_struct)

    fake_lib = SimpleNamespace(
        SherpaOnnxCreateOfflineTts=_Fn(lambda _cfg: 505),
        SherpaOnnxDestroyOfflineTts=_Fn(lambda _ptr: destroyed.__setitem__("tts", destroyed["tts"] + 1)),
        SherpaOnnxOfflineTtsSampleRate=_Fn(lambda _ptr: 22050),
        SherpaOnnxOfflineTtsNumSpeakers=_Fn(lambda _ptr: 1),
        SherpaOnnxOfflineTtsGenerateWithConfig=_Fn(_gen),
        SherpaOnnxDestroyOfflineTtsGeneratedAudio=_Fn(
            lambda _ptr: destroyed.__setitem__("audio", destroyed["audio"] + 1)
        ),
    )

    engine = SherpaOnnxTtsEngine(
        runtime_dir=root,
        model_path=root / "m.onnx",
        lexicon_path=root / "lex.txt",
        tokens_path=root / "tok.txt",
        cdll_loader=lambda _p: fake_lib,
    )
    orig_validate = engine._validate_synthesis_params

    def _track_validate(text: str, **kwargs: object) -> str:
        res = orig_validate(text, **kwargs)  # type: ignore[arg-type]
        if text == "Two.":
            op2_entered.set()
        return res

    engine._validate_synthesis_params = _track_validate  # type: ignore[method-assign]
    try:
        shared_ev = threading.Event()
        task1 = asyncio.create_task(engine.synthesize_async("One.", cancel_event=shared_ev))
        await asyncio.to_thread(op1_in_native.wait, 2.0)
        assert op1_in_native.is_set()
        task2 = asyncio.create_task(engine.synthesize_async("Two.", cancel_event=shared_ev))
        await asyncio.to_thread(op2_entered.wait, 2.0)
        assert op2_entered.is_set()
        shared_ev.set()
        results = await asyncio.wait_for(asyncio.gather(task1, task2, return_exceptions=True), timeout=2.0)
        assert len(results) == 2
        for res in results:
            assert isinstance(res, ValidationError)
            assert "cancelled" in str(res).lower()
        assert destroyed["audio"] == 1
        assert engine._lock.acquire(blocking=False)
        engine._lock.release()
    finally:
        engine._validate_synthesis_params = orig_validate  # type: ignore[method-assign]
        engine.close()
    assert destroyed == {"audio": 1, "tts": 1}


@pytest.mark.anyio
async def test_sherpa_synthesize_async_task_cancel_does_not_mutate_shared_event(tmp_path: object) -> None:
    """Cancelling one synthesize_async task must not set a caller-owned shared cancel_event."""
    import asyncio
    import ctypes
    import threading
    from pathlib import Path
    from types import SimpleNamespace

    from pico.core.errors import ValidationError
    from pico.perception.audio.sherpa_tts import SherpaOnnxGeneratedAudio, SherpaOnnxTtsEngine

    root = Path(str(tmp_path))
    (root / "sherpa-onnx-c-api.dll").write_bytes(b"dll")
    for name in ("m.onnx", "lex.txt", "tok.txt"):
        (root / name).write_bytes(b"x")

    audio_buf = (ctypes.c_float * 4)(0.1, 0.2, 0.1, 0.2)
    audio_struct = SherpaOnnxGeneratedAudio(samples=audio_buf, n=4, sample_rate=22050)
    entered = threading.Event()
    destroyed = {"audio": 0, "tts": 0}
    call_no = {"n": 0}

    class _Fn:
        def __init__(self, fn: object) -> None:
            self._fn = fn
            self.argtypes: list[object] = []
            self.restype: object = None

        def __call__(self, *args: object) -> object:
            return self._fn(*args)  # type: ignore[operator]

    def _gen(_tts: object, _text: bytes, _gcfg: object, cb: object, _arg: object) -> object:
        call_no["n"] += 1
        if call_no["n"] == 1:
            entered.set()
            for _ in range(100):
                if cb(audio_buf, 4, 0.5, None) == 0:  # type: ignore[operator]
                    break
                threading.Event().wait(0.01)
        else:
            cb(audio_buf, 4, 1.0, None)  # type: ignore[operator]
        return ctypes.pointer(audio_struct)

    fake_lib = SimpleNamespace(
        SherpaOnnxCreateOfflineTts=_Fn(lambda _cfg: 404),
        SherpaOnnxDestroyOfflineTts=_Fn(lambda _ptr: destroyed.__setitem__("tts", destroyed["tts"] + 1)),
        SherpaOnnxOfflineTtsSampleRate=_Fn(lambda _ptr: 22050),
        SherpaOnnxOfflineTtsNumSpeakers=_Fn(lambda _ptr: 1),
        SherpaOnnxOfflineTtsGenerateWithConfig=_Fn(_gen),
        SherpaOnnxDestroyOfflineTtsGeneratedAudio=_Fn(
            lambda _ptr: destroyed.__setitem__("audio", destroyed["audio"] + 1)
        ),
    )

    engine = SherpaOnnxTtsEngine(
        runtime_dir=root,
        model_path=root / "m.onnx",
        lexicon_path=root / "lex.txt",
        tokens_path=root / "tok.txt",
        cdll_loader=lambda _p: fake_lib,
    )
    try:
        shared_ev = threading.Event()
        task_a = asyncio.create_task(engine.synthesize_async("First.", cancel_event=shared_ev))
        await asyncio.to_thread(entered.wait, 2.0)
        assert entered.is_set()
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task_a, timeout=2.0)
        # 1. Shared caller event MUST remain unset
        assert not shared_ev.is_set()
        # 2. Native resource destroyed before cancellation propagated
        assert destroyed["audio"] == 1
        # 3. Sibling operation using the same shared event succeeds
        sibling_res = await engine.synthesize_async("Second.", cancel_event=shared_ev)
        assert sibling_res.n_samples == 4
        assert not shared_ev.is_set()
        # 4. Explicit caller cancellation still cancels operations sharing the event
        shared_ev.set()
        with pytest.raises(ValidationError, match="cancelled"):
            await engine.synthesize_async("Third.", cancel_event=shared_ev)
    finally:
        engine.close()
    assert destroyed == {"audio": 2, "tts": 1}
