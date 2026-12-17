"""Audio session manager and speech adapter interfaces for PICO voice runtime (Milestone P11.3).

Architectural Invariants:
1. Push-to-talk only: No background or wake-word listening without explicit local user consent.
2. Ephemeral audio memory: Mutable bytearray buffers are actively zeroed in finally blocks on
   success, failure, cancellation, and shutdown. Raw audio is never persisted to disk.
3. Truthful device reporting: microphone_active is True ONLY while genuine capture device is recording.
4. Privacy classification: Audio perception data defaults to INTERNAL and is strictly pinned locally.
5. Fail closed: When local STT runtime is uninstalled, stop_session reports capability unavailable
   rather than fabricating recognized speech from untrusted inputs.
"""

from __future__ import annotations

import base64
import logging
import threading
import time
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

from pico.core.config import settings
from pico.core.errors import AuthorizationError, ValidationError
from pico.perception.audio.capture import (
    AudioCaptureError,
    BaseAudioCaptureDevice,
    zeroize_bytearray,
)
from pico.perception.audio.validation import validate_audio_payload
from pico.perception.classification import (
    compute_trusted_perception_classification,
    validate_trusted_source_device,
)
from pico.perception.contracts import (
    AudioCaptureState,
    AudioSessionStartResponse,
    AudioSessionStopResponse,
    AudioSynthesisResponse,
    Modality,
    NormalizedPerceptionEvent,
    RetentionPolicy,
)

logger = logging.getLogger(__name__)

AUDIO_SESSION_TTL_SECONDS = 300.0  # 5 minutes


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class BaseSpeechToTextAdapter(ABC):
    """Abstract interface for local speech-to-text recognition engines."""

    is_mock: bool = False
    is_simulated: bool = False

    @abstractmethod
    def is_available(self) -> bool:
        """Report whether local STT runtime and model weights are installed."""

    @abstractmethod
    def get_provider_name(self) -> str:
        """Report descriptive provider/model name."""

    @abstractmethod
    async def transcribe(self, audio_bytes: bytes | bytearray, audio_format: str = "wav") -> tuple[str, float]:
        """Transcribe validated audio bytes. Returns (transcription_text, confidence_score)."""


class BaseTextToSpeechAdapter(ABC):
    """Abstract interface for local text-to-speech synthesis engines."""

    is_mock: bool = False
    is_simulated: bool = False

    @abstractmethod
    def is_available(self) -> bool:
        """Report whether local TTS runtime is installed."""

    @abstractmethod
    def get_provider_name(self) -> str:
        """Report descriptive provider name."""

    @abstractmethod
    async def synthesize(self, text: str, voice_id: str | None = None, speed: float = 1.0) -> tuple[bytes, float]:
        """Synthesize text to audio. Returns (audio_bytes, duration_seconds)."""


class LocalWhisperSpeechToTextAdapter(BaseSpeechToTextAdapter):
    """Production local STT adapter (planned for Milestone P11.3.2).

    Honest capability reporting: reports unavailable until local speech model
    weights and runtime dependencies are qualified and installed.
    """

    is_mock: bool = False
    is_simulated: bool = False

    def is_available(self) -> bool:
        return False

    def get_provider_name(self) -> str:
        return "local_whisper (unavailable)"

    async def transcribe(self, audio_bytes: bytes | bytearray, audio_format: str = "wav") -> tuple[str, float]:
        raise ValidationError(
            "Speech transcription runtime is unavailable. Audio transcription "
            "requires an installed local STT engine (planned for Milestone P11.3.2)."
        )


class MockSpeechToTextAdapter(BaseSpeechToTextAdapter):
    """Deterministic in-memory speech-to-text adapter for test injection ONLY.

    Never used in production flow. Requires explicit injection into AudioSessionManager.
    """

    is_mock: bool = True
    is_simulated: bool = True

    def __init__(self, default_transcription: str = "Hello PICO, check system status.") -> None:
        self.default_transcription = default_transcription

    def is_available(self) -> bool:
        return True

    def get_provider_name(self) -> str:
        return "mock_stt"

    async def transcribe(self, audio_bytes: bytes | bytearray, audio_format: str = "wav") -> tuple[str, float]:
        if not audio_bytes:
            raise ValidationError("Audio payload is empty.")
        return self.default_transcription, 0.95


class MockTextToSpeechAdapter(BaseTextToSpeechAdapter):
    is_mock: bool = True
    is_simulated: bool = True

    def is_available(self) -> bool:
        return True

    def get_provider_name(self) -> str:
        return "mock_tts"

    async def synthesize(self, text: str, voice_id: str | None = None, speed: float = 1.0) -> tuple[bytes, float]:
        wav_header = (
            b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
            b"\x80>\x00\x00\x80>\x00\x00\x01\x00\x08\x00data\x00\x00\x00\x00"
        )
        duration = max(0.5, len(text) * 0.05)
        return wav_header, duration


class LocalTextToSpeechAdapter(BaseTextToSpeechAdapter):
    is_mock: bool = False
    is_simulated: bool = False

    def is_available(self) -> bool:
        return False

    def get_provider_name(self) -> str:
        return "local_piper (unavailable)"

    async def synthesize(self, text: str, voice_id: str | None = None, speed: float = 1.0) -> tuple[bytes, float]:
        raise ValidationError(
            "Local speech synthesis runtime is unavailable. Audio synthesis "
            "requires an installed local TTS runtime (planned for Milestone P11.3.4)."
        )


MAX_TTS_TEXT_CHARS = 4096


class SherpaOnnxTextToSpeechAdapter(BaseTextToSpeechAdapter):
    """Disabled-by-default local CPU TTS adapter backed by sherpa-onnx C API (Stage 4 prototype).

    Honest capability reporting: ``is_available()`` remains ``False`` by default
    until Stage 4 qualification (GATE-VOICE-03/08/10) and activation are complete.
    """

    is_mock: bool = False
    is_simulated: bool = False

    def __init__(
        self,
        *,
        runtime_dir: str | None = None,
        model_path: str | None = None,
        lexicon_path: str | None = None,
        tokens_path: str | None = None,
        num_threads: int = 2,
        enabled: bool = False,
    ) -> None:
        self._runtime_dir = runtime_dir
        self._model_path = model_path
        self._lexicon_path = lexicon_path
        self._tokens_path = tokens_path
        self._num_threads = max(1, min(4, int(num_threads)))
        self._enabled = bool(enabled)

    def is_available(self) -> bool:
        if not self._enabled:
            return False
        from pathlib import Path

        if not all([self._runtime_dir, self._model_path, self._lexicon_path, self._tokens_path]):
            return False
        dll_path = Path(self._runtime_dir) / "sherpa-onnx-c-api.dll"
        return (
            dll_path.is_file()
            and Path(self._model_path).is_file()
            and Path(self._lexicon_path).is_file()
            and Path(self._tokens_path).is_file()
        )

    def get_provider_name(self) -> str:
        if self.is_available():
            return "sherpa_onnx_tts"
        return "sherpa_onnx_tts (unavailable)"

    @staticmethod
    def _encode_pcm16_wav_in_memory(samples_ptr: Any, n_samples: int, sample_rate: int) -> bytes:
        import io
        import wave

        pcm_buf = bytearray(n_samples * 2)
        try:
            for i in range(n_samples):
                val = max(-1.0, min(1.0, float(samples_ptr[i])))
                iv = int(val * 32767.0)
                pcm_buf[2 * i] = iv & 0xFF
                pcm_buf[2 * i + 1] = (iv >> 8) & 0xFF
            wav_io = io.BytesIO()
            with wave.open(wav_io, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(pcm_buf)
            return wav_io.getvalue()
        finally:
            from pico.perception.audio.capture import zeroize_bytearray

            zeroize_bytearray(pcm_buf)

    async def synthesize(
        self,
        text: str,
        voice_id: str | None = None,
        speed: float = 1.0,
        cancel_event: Any = None,
    ) -> tuple[bytes, float]:
        if not self.is_available():
            raise ValidationError(
                "Local speech synthesis runtime is unavailable. sherpa-onnx TTS "
                "remains disabled until Stage 4 qualification is complete."
            )
        if not isinstance(text, str) or not text.strip():
            raise ValidationError("TTS input text must be a non-empty string.")
        if len(text) > MAX_TTS_TEXT_CHARS:
            raise ValidationError(f"TTS input text exceeds maximum length of {MAX_TTS_TEXT_CHARS} characters.")
        if speed < 0.5 or speed > 2.0:
            raise ValidationError(f"TTS speed must be between 0.5 and 2.0, got {speed}.")
        if cancel_event is not None and cancel_event.is_set():
            raise ValidationError("TTS synthesis cancelled before execution.")

        import ctypes
        import os

        dll_path = os.path.join(str(self._runtime_dir), "sherpa-onnx-c-api.dll")
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(self._runtime_dir))
        lib = ctypes.CDLL(dll_path)

        progress_cb_type = ctypes.CFUNCTYPE(
            ctypes.c_int32, ctypes.POINTER(ctypes.c_float), ctypes.c_int32, ctypes.c_float, ctypes.c_void_p
        )
        tts_ptr = None
        audio_ptr = None
        try:
            tts_ptr = self._create_tts_handle(lib, ctypes)
            if not tts_ptr:
                raise ValidationError("Failed to initialize sherpa-onnx offline TTS runtime.")
            sid = int(voice_id) if (voice_id is not None and str(voice_id).isdigit()) else 0
            cancelled = {"flag": False}

            @progress_cb_type
            def _on_progress(_samples: Any, _n: int, _p: float, _arg: Any) -> int:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled["flag"] = True
                    return 0
                return 1

            audio_ptr = self._generate_audio(lib, ctypes, tts_ptr, text, sid, float(speed), _on_progress)
            if cancelled["flag"] or (cancel_event is not None and cancel_event.is_set()):
                raise ValidationError("TTS synthesis cancelled.")
            if not audio_ptr or int(audio_ptr.contents.n) <= 0:
                raise ValidationError("sherpa-onnx offline TTS produced empty audio output.")
            n_samples = int(audio_ptr.contents.n)
            sample_rate = int(audio_ptr.contents.sample_rate)
            wav_bytes = self._encode_pcm16_wav_in_memory(audio_ptr.contents.samples, n_samples, sample_rate)
            return wav_bytes, n_samples / float(sample_rate)
        finally:
            if audio_ptr:
                lib.SherpaOnnxDestroyOfflineTtsGeneratedAudio(audio_ptr)
            if tts_ptr:
                lib.SherpaOnnxDestroyOfflineTts(tts_ptr)

    def _create_tts_handle(self, lib: Any, ctypes_mod: Any) -> Any:
        # Subclasses/tests may mock _create_tts_handle or provide full C structs.
        raise ValidationError("sherpa-onnx C-API struct initialization requires explicit Stage 4 runtime binding.")

    def _generate_audio(
        self, lib: Any, ctypes_mod: Any, tts_ptr: Any, text: str, sid: int, speed: float, cb: Any
    ) -> Any:
        raise ValidationError("sherpa-onnx C-API generation requires explicit Stage 4 runtime binding.")


class AudioSession:
    """State record for a single push-to-talk audio session."""

    def __init__(
        self,
        session_id: str,
        source_device: str,
        user_consent: bool,
        operator_id: str | None = None,
        conversation_id: str | None = None,
    ) -> None:
        self.session_id = session_id
        self.source_device = source_device
        self.user_consent = user_consent
        self.operator_id = operator_id
        self.conversation_id = conversation_id
        self.state = AudioCaptureState.CAPTURING
        self.started_at = utc_now()
        self.completed_at: datetime | None = None
        self.transcription: str | None = None
        self.confidence: float = 0.0
        self.duration_seconds: float = 0.0
        self.delivered: bool = False
        self.delivered_at: datetime | None = None
        self.delivered_message_id: str | None = None
        self._delivery_lock = threading.Lock()


class AudioSessionManager:
    """Manages explicit push-to-talk audio capture sessions.

    Non-negotiable invariants:
    1. Push-to-talk only: No background or wake-word listening without explicit activation.
    2. Microphone capture starts ONLY after explicit local user consent.
    3. Ephemeral audio memory: Mutable bytearray buffers are zeroed on all lifecycle exits.
    4. Audio data is classified INTERNAL and NEVER sent to cloud services.
    5. Truthful status: microphone_active is True ONLY while genuine capture device is recording.
    6. Concurrency: Enforces single active recording session policy.
    """

    def __init__(
        self,
        stt_adapter: BaseSpeechToTextAdapter | None = None,
        tts_adapter: BaseTextToSpeechAdapter | None = None,
        capture_device: BaseAudioCaptureDevice | None = None,
    ) -> None:
        self.stt_adapter = stt_adapter or LocalWhisperSpeechToTextAdapter()
        self.tts_adapter = tts_adapter or LocalTextToSpeechAdapter()
        self.capture_device = capture_device
        self._active_sessions: dict[str, AudioSession] = {}
        self._lifecycle_lock = threading.RLock()

    def get_session(self, session_id: str) -> AudioSession | None:
        return self._active_sessions.get(session_id)

    def prune_expired_sessions(self) -> None:
        """Prune stale sessions older than AUDIO_SESSION_TTL_SECONDS to avoid memory leaks.

        Safely releases hardware and mutable buffers for abandoned capture sessions before pruning.
        """
        with self._lifecycle_lock:
            now = utc_now()
            expired_ids: list[str] = []
            for sid, s in list(self._active_sessions.items()):
                if (now - s.started_at).total_seconds() > AUDIO_SESSION_TTL_SECONDS:
                    if s.state in (AudioCaptureState.CAPTURING, AudioCaptureState.PROCESSING):
                        # Abandoned capture session exceeded TTL: safely cancel physical device.
                        if self.capture_device and self.capture_device.is_active():
                            try:
                                self.capture_device.cancel_capture()
                            except Exception as exc:
                                logger.warning(
                                    "Error cancelling capture device during expired session pruning: %s",
                                    exc,
                                )
                        s.state = AudioCaptureState.FAILED
                    expired_ids.append(sid)

            for sid in expired_ids:
                self._active_sessions.pop(sid, None)

    def get_status(self) -> dict[str, Any]:
        mic_active = self.capture_device.is_active() if self.capture_device else False
        phys_connected = self.capture_device.is_available() if self.capture_device else False
        return {
            "enabled": settings.PERCEPTION_ENABLED,
            "physical_microphone_connected": phys_connected,
            "microphone_active": mic_active,
            "active_sessions_count": sum(
                1 for s in self._active_sessions.values() if s.state == AudioCaptureState.CAPTURING
            ),
            "stt_available": self.stt_adapter.is_available() and not getattr(self.stt_adapter, "is_mock", False),
            "stt_provider": self.stt_adapter.get_provider_name(),
            "stt_is_mock": getattr(self.stt_adapter, "is_mock", False),
            "tts_available": self.tts_adapter.is_available() and not getattr(self.tts_adapter, "is_mock", False),
            "tts_provider": self.tts_adapter.get_provider_name(),
            "tts_is_mock": getattr(self.tts_adapter, "is_mock", False),
            "live_speech_capture_available": phys_connected,
            "api_endpoint_available": True,
            "max_capture_seconds": settings.AUDIO_CAPTURE_MAX_SECONDS,
            "max_payload_bytes": settings.AUDIO_MAX_PAYLOAD_BYTES,
            "capture_device": self.capture_device.get_device_info() if self.capture_device else None,
            "graphical_indicator_note": (
                "Observable microphone_active status contract available. Physical capture active."
                if mic_active
                else "Observable microphone_active status contract available. Physical microphone driver is not active."
            ),
        }

    def start_session(
        self,
        user_consent: bool,
        source_device: str = "mic:local",
        operator_id: str | None = None,
        conversation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AudioSessionStartResponse:
        if not settings.PERCEPTION_ENABLED:
            raise ValidationError("Perception subsystem is disabled.")

        if not user_consent:
            raise AuthorizationError("Explicit user consent is mandatory for audio capture.")

        clean_device = validate_trusted_source_device(Modality.AUDIO, source_device)

        with self._lifecycle_lock:
            self.prune_expired_sessions()

            # Enforce single active recording session policy
            active_captures = [
                s
                for s in self._active_sessions.values()
                if s.state in (AudioCaptureState.CAPTURING, AudioCaptureState.PROCESSING)
            ]
            if active_captures:
                raise AudioCaptureError(
                    "A recording session is already active. Complete or cancel the active session first."
                )

            session_id = f"aud_{uuid.uuid4().hex[:16]}"
            session = AudioSession(
                session_id=session_id,
                source_device=clean_device,
                user_consent=user_consent,
                operator_id=operator_id,
                conversation_id=conversation_id,
            )

            mic_active = False
            if self.capture_device:
                self.capture_device.start_capture()
                mic_active = self.capture_device.is_active()

            self._active_sessions[session_id] = session

        message = (
            "Push-to-talk recording session initialized (microphone active)."
            if mic_active
            else "Push-to-talk session initialized (hardware driver inactive; client payload required)."
        )

        return AudioSessionStartResponse(
            session_id=session_id,
            state=session.state,
            microphone_active=mic_active,
            started_at=session.started_at,
            message=message,
        )

    async def stop_session(
        self,
        session_id: str,
        audio_base64: str | None = None,
        audio_format: str = "wav",
        client_duration_seconds: float | None = None,
    ) -> tuple[AudioSessionStopResponse, NormalizedPerceptionEvent]:
        with self._lifecycle_lock:
            session = self._active_sessions.get(session_id)
            if not session:
                raise ValidationError(f"Audio session '{session_id}' not found.")

            if session.state != AudioCaptureState.CAPTURING:
                raise ValidationError(f"Session '{session_id}' is in '{session.state.value}' state, not capturing.")

            session.state = AudioCaptureState.PROCESSING

            # Retrieve audio payload into a mutable bytearray
            audio_buffer: bytearray | None = None
            if audio_base64:
                try:
                    decoded = base64.b64decode(audio_base64)
                    audio_buffer = bytearray(decoded)
                except Exception as e:
                    session.state = AudioCaptureState.FAILED
                    raise ValidationError(f"Invalid base64 audio payload: {e}") from e
            elif self.capture_device and self.capture_device.is_active():
                try:
                    audio_buffer = self.capture_device.stop_capture()
                except Exception as exc:
                    session.state = AudioCaptureState.FAILED
                    try:
                        self.capture_device.cancel_capture()
                    except Exception:
                        pass
                    if not isinstance(exc, ValidationError):
                        raise AudioCaptureError(f"Audio capture stop failed: {exc}") from exc
                    raise
            else:
                session.state = AudioCaptureState.FAILED
                raise ValidationError("Audio payload is empty or missing. Transcription requires an audio payload.")

            if not audio_buffer:
                session.state = AudioCaptureState.FAILED
                raise ValidationError("Audio payload is empty or missing. Transcription requires an audio payload.")

        start_t = time.perf_counter()
        elapsed = 0.0

        try:
            # Enforce size limits and structural format validity first
            validate_audio_payload(
                audio_buffer,
                max_bytes=settings.AUDIO_MAX_PAYLOAD_BYTES,
                expected_format=audio_format,
            )

            # Honest capability verification: fail closed if production STT runtime is unavailable
            if not self.stt_adapter.is_available():
                session.state = AudioCaptureState.FAILED
                if self.capture_device and self.capture_device.is_active():
                    self.capture_device.cancel_capture()
                raise ValidationError("Speech transcription runtime is unavailable. No local STT engine is installed.")

            # Transcribe through STT adapter
            transcription, confidence = await self.stt_adapter.transcribe(
                audio_bytes=audio_buffer,
                audio_format=audio_format,
            )
            elapsed = time.perf_counter() - start_t
            session.transcription = transcription
            session.confidence = confidence
            session.state = AudioCaptureState.COMPLETED
            session.completed_at = utc_now()
        except Exception as exc:
            session.state = AudioCaptureState.FAILED
            if not isinstance(exc, ValidationError):
                raise ValidationError(f"Speech transcription failed: {exc}") from exc
            raise
        finally:
            # INVARIANT: Zero mutable audio buffer in place on all exits
            zeroize_bytearray(audio_buffer)

        duration_sec = client_duration_seconds or max(0.5, round(elapsed, 2))
        session.duration_seconds = duration_sec
        effective_classification = compute_trusted_perception_classification(
            modality=Modality.AUDIO,
            source_device=session.source_device,
        )

        event = NormalizedPerceptionEvent(
            modality=Modality.AUDIO,
            event_type="speech_transcribed",
            source_device_id=session.source_device,
            data_classification=effective_classification,
            confidence=session.confidence,
            raw_payload_scrubbed=True,
            structured_data={
                "transcription": session.transcription,
                "duration_seconds": duration_sec,
                "audio_format": audio_format,
                "stt_provider": self.stt_adapter.get_provider_name(),
                "stt_is_mock": getattr(self.stt_adapter, "is_mock", False),
            },
            provenance=f"audio:{session.source_device}:{session_id}",
            retention_policy=RetentionPolicy.SHORT_TERM_AUDIT,
            session_id=session_id,
        )

        response = AudioSessionStopResponse(
            session_id=session_id,
            state=session.state,
            transcription=session.transcription,
            confidence=session.confidence,
            duration_seconds=duration_sec,
            event_id=event.event_id,
            data_classification=effective_classification,
            provenance=event.provenance,
        )
        return response, event

    def cancel_session(self, session_id: str) -> AudioSessionStartResponse:
        with self._lifecycle_lock:
            session = self._active_sessions.get(session_id)
            if not session:
                raise ValidationError(f"Audio session '{session_id}' not found.")

            if self.capture_device and self.capture_device.is_active():
                self.capture_device.cancel_capture()

            with session._delivery_lock:
                session.state = AudioCaptureState.CANCELLED
                session.completed_at = utc_now()

        return AudioSessionStartResponse(
            session_id=session_id,
            state=session.state,
            microphone_active=False,
            started_at=session.started_at,
            message="Audio session cancelled and temporary resources zeroed.",
        )

    def shutdown(self) -> None:
        """Cancel all active sessions, release hardware capture devices, and zero memory buffers."""
        with self._lifecycle_lock:
            for session_id in list(self._active_sessions.keys()):
                try:
                    self.cancel_session(session_id)
                except Exception:
                    pass
            if self.capture_device and self.capture_device.is_active():
                try:
                    self.capture_device.cancel_capture()
                except Exception:
                    pass
            self._active_sessions.clear()

    async def synthesize_speech(
        self,
        text: str,
        voice_id: str | None = None,
        speed: float = 1.0,
    ) -> AudioSynthesisResponse:
        if not settings.PERCEPTION_ENABLED:
            raise ValidationError("Perception subsystem is disabled.")

        audio_bytes, duration = await self.tts_adapter.synthesize(text, voice_id=voice_id, speed=speed)
        b64 = base64.b64encode(audio_bytes).decode("ascii") if audio_bytes else None

        return AudioSynthesisResponse(
            audio_base64=b64,
            audio_format="wav",
            duration_seconds=duration,
            synthesizer_provider=self.tts_adapter.get_provider_name(),
            is_simulated=isinstance(self.tts_adapter, MockTextToSpeechAdapter),
        )
