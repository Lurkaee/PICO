"""Internal sherpa-onnx v2.0.4 C-API TTS engine and deterministic text normalizer (P11.3 Stage 4).

This module provides an isolated local CPU inference engine backed by
``sherpa-onnx-c-api.dll``. It is NOT a production-enabled capability; public
``SherpaOnnxTextToSpeechAdapter`` remains disabled by default until Stage 4
qualification (GATE-VOICE-03/08/10) and explicit activation are complete.
"""

from __future__ import annotations

import asyncio
import ctypes
import datetime
import io
import math
import os
import re
import threading
import time
import wave
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from pico.core.errors import ValidationError
from pico.perception.audio.capture import zeroize_bytearray

MAX_TTS_TEXT_CHARS = 4096
MIN_TTS_SPEED = 0.5
MAX_TTS_SPEED = 2.0
MIN_TTS_THREADS = 1
MAX_TTS_THREADS = 4

# Known acronyms whose spelled-out pronunciation avoids lexicon OOV skips.
_SPOKEN_ACRONYMS: dict[str, str] = {
    "API": "A P I",
    "CPU": "C P U",
    "DNS": "D N S",
    "ETW": "E T W",
    "GPU": "G P U",
    "HTTP": "H T T P",
    "JSON": "jay son",
    "LLM": "L L M",
    "ONNX": "on x",
    "PCM": "P C M",
    "RAM": "ram",
    "RTF": "R T F",
    "SQL": "S Q L",
    "STT": "S T T",
    "TCP": "T C P",
    "TTS": "T T S",
    "UDP": "U D P",
    "VRAM": "V ram",
    "WAV": "wave",
    "WER": "W E R",
}

_ONES = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
)
_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
_MONTHS = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _int_to_words(n: int) -> str:
    """Convert a non-negative integer (< 1,000,000,000) into English words."""
    if n < 0:
        return "minus " + _int_to_words(-n)
    if n < 20:
        return _ONES[n]
    if n < 100:
        ten, rem = divmod(n, 10)
        return _TENS[ten] if rem == 0 else f"{_TENS[ten]} {_ONES[rem]}"
    if n < 1000:
        hund, rem = divmod(n, 100)
        return f"{_ONES[hund]} hundred" if rem == 0 else f"{_ONES[hund]} hundred {_int_to_words(rem)}"
    if n < 1_000_000:
        thou, rem = divmod(n, 1000)
        return f"{_int_to_words(thou)} thousand" if rem == 0 else f"{_int_to_words(thou)} thousand {_int_to_words(rem)}"
    if n < 1_000_000_000:
        mil, rem = divmod(n, 1_000_000)
        return f"{_int_to_words(mil)} million" if rem == 0 else f"{_int_to_words(mil)} million {_int_to_words(rem)}"
    return " ".join(_ONES[int(ch)] for ch in str(n))


def _expand_date_match(match: re.Match[str]) -> str:
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    try:
        datetime.date(year, month, day)
    except ValueError:
        return match.group(0)
    return f"{_MONTHS[month]} {_int_to_words(day)}, {_int_to_words(year)}"


def _expand_time_match(match: re.Match[str]) -> str:
    hour, minute = int(match.group(1)), int(match.group(2))
    ampm = (match.group(3) or "").strip().upper()
    if ampm:
        if not (1 <= hour <= 12 and 0 <= minute <= 59):
            return match.group(0)
    elif not (0 <= hour <= 23 and 0 <= minute <= 59):
        return match.group(0)
    min_words = "o clock" if minute == 0 else (f"oh {_int_to_words(minute)}" if minute < 10 else _int_to_words(minute))
    suffix = ""
    if ampm == "AM":
        suffix = " A M"
    elif ampm == "PM":
        suffix = " P M"
    return f"{_int_to_words(hour)} {min_words}{suffix}".strip()


def _expand_number_match(match: re.Match[str]) -> str:
    raw = match.group(0).replace(",", "")
    prefix = ""
    if raw.startswith("-"):
        prefix = "minus "
        raw = raw[1:]
    if "." in raw:
        int_part, frac_part = raw.split(".", 1)
        frac_words = " ".join(_ONES[int(ch)] for ch in frac_part)
        return f"{prefix}{_int_to_words(int(int_part))} point {frac_words}"
    return f"{prefix}{_int_to_words(int(raw))}"


def normalize_tts_text(text: str) -> str:
    """Deterministically normalize English text for lexicon-based sherpa-onnx TTS.

    Supported normalizations:
    - Unicode dashes (em/en dash) and smart quotes.
    - Valid ISO calendar dates (``YYYY-MM-DD``); invalid dates such as
      ``2026-02-31`` are left unchanged.
    - Valid 12-hour times (``1..12:00..59 AM/PM``) and 24-hour times
      (``0..23:00..59``); invalid times are left unchanged.
    - Negative/positive integers, comma-grouped numbers, and decimals (integers
      ``>= 1,000,000,000`` are read digit-by-digit).
    - Hyphenated words/technical terms involving letters (e.g. ``UTF-8``) and
      exact uppercase acronyms in ``_SPOKEN_ACRONYMS``.
    """
    if not isinstance(text, str):
        raise ValidationError("TTS input text must be a string.")
    if "\x00" in text:
        raise ValidationError("TTS input text contains NUL bytes.")
    try:
        text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValidationError("TTS input text contains invalid UTF-8 surrogates.") from exc

    cleaned = text.strip()
    if not cleaned:
        raise ValidationError("TTS input text must be a non-empty string.")
    if len(cleaned) > MAX_TTS_TEXT_CHARS:
        raise ValidationError(f"TTS input text exceeds maximum length of {MAX_TTS_TEXT_CHARS} characters.")

    # Normalize Unicode dashes/quotes
    cleaned = cleaned.replace("\u2014", ", ").replace("\u2013", ", ")
    cleaned = cleaned.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')

    # Dates (YYYY-MM-DD) and times (HH:MM [AM|PM])
    cleaned = re.sub(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", _expand_date_match, cleaned)
    cleaned = re.sub(r"\b(\d{1,2}):(\d{2})(?i:\s*(AM|PM))?\b", _expand_time_match, cleaned)

    # Units like Hz / kHz
    cleaned = re.sub(r"\bHz\b", "hertz", cleaned)
    cleaned = re.sub(r"\bkHz\b", "kilohertz", cleaned)

    # Hyphenated words/technical terms with at least one letter -> space-separated; standalone dashes -> comma pause
    cleaned = re.sub(r"(?<=[A-Za-z])-(?=\w)|(?<=\w)-(?=[A-Za-z])", " ", cleaned)
    cleaned = re.sub(r"\s+-\s+", ", ", cleaned)

    # Numbers with optional sign, commas, and decimals (avoid mangling unexpanded dates/times)
    cleaned = re.sub(
        r"(?<![\w.:-])(?:-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?![\w:-]|\.\d)",
        _expand_number_match,
        cleaned,
    )

    # Known acronyms (case-sensitive uppercase)
    for acr, spoken in _SPOKEN_ACRONYMS.items():
        cleaned = re.sub(rf"\b{re.escape(acr)}\b", spoken, cleaned)

    # Collapse whitespace
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def split_tts_clauses(text: str, max_clause_chars: int = 90) -> list[str]:
    """Split normalized text at sentence/clause boundaries to reduce first-chunk latency."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?;:])\s+|,\s+(?=[a-zA-Z])", text) if p.strip()]
    if not parts:
        return [text]
    clauses: list[str] = []
    for part in parts:
        if len(part) <= max_clause_chars:
            clauses.append(part)
            continue
        words = part.split()
        cur: list[str] = []
        for w in words:
            if cur and sum(len(x) + 1 for x in cur) + len(w) > max_clause_chars:
                clauses.append(" ".join(cur))
                cur = [w]
            else:
                cur.append(w)
        if cur:
            clauses.append(" ".join(cur))
    return clauses


# ---------------------------------------------------------------------------
# Exact sherpa-onnx v2.0.4 C-API structures (c-api.h lines 2309-2934)
# ---------------------------------------------------------------------------


class SherpaOnnxOfflineTtsVitsModelConfig(ctypes.Structure):
    _fields_ = [
        ("model", ctypes.c_char_p),
        ("lexicon", ctypes.c_char_p),
        ("tokens", ctypes.c_char_p),
        ("data_dir", ctypes.c_char_p),
        ("noise_scale", ctypes.c_float),
        ("noise_scale_w", ctypes.c_float),
        ("length_scale", ctypes.c_float),
        ("dict_dir", ctypes.c_char_p),
    ]


class SherpaOnnxOfflineTtsMatchaModelConfig(ctypes.Structure):
    _fields_ = [
        ("acoustic_model", ctypes.c_char_p),
        ("vocoder", ctypes.c_char_p),
        ("lexicon", ctypes.c_char_p),
        ("tokens", ctypes.c_char_p),
        ("data_dir", ctypes.c_char_p),
        ("noise_scale", ctypes.c_float),
        ("length_scale", ctypes.c_float),
        ("dict_dir", ctypes.c_char_p),
    ]


class SherpaOnnxOfflineTtsKokoroModelConfig(ctypes.Structure):
    _fields_ = [
        ("model", ctypes.c_char_p),
        ("voices", ctypes.c_char_p),
        ("tokens", ctypes.c_char_p),
        ("data_dir", ctypes.c_char_p),
        ("length_scale", ctypes.c_float),
        ("dict_dir", ctypes.c_char_p),
        ("lexicon", ctypes.c_char_p),
        ("lang", ctypes.c_char_p),
    ]


class SherpaOnnxOfflineTtsKittenModelConfig(ctypes.Structure):
    _fields_ = [
        ("model", ctypes.c_char_p),
        ("voices", ctypes.c_char_p),
        ("tokens", ctypes.c_char_p),
        ("data_dir", ctypes.c_char_p),
        ("length_scale", ctypes.c_float),
        ("lexicon", ctypes.c_char_p),
    ]


class SherpaOnnxOfflineTtsZipvoiceModelConfig(ctypes.Structure):
    _fields_ = [
        ("tokens", ctypes.c_char_p),
        ("encoder", ctypes.c_char_p),
        ("decoder", ctypes.c_char_p),
        ("vocoder", ctypes.c_char_p),
        ("data_dir", ctypes.c_char_p),
        ("lexicon", ctypes.c_char_p),
        ("feat_scale", ctypes.c_float),
        ("t_shift", ctypes.c_float),
        ("target_rms", ctypes.c_float),
        ("guidance_scale", ctypes.c_float),
    ]


class SherpaOnnxOfflineTtsPocketModelConfig(ctypes.Structure):
    _fields_ = [
        ("lm_flow", ctypes.c_char_p),
        ("lm_main", ctypes.c_char_p),
        ("encoder", ctypes.c_char_p),
        ("decoder", ctypes.c_char_p),
        ("text_conditioner", ctypes.c_char_p),
        ("vocab_json", ctypes.c_char_p),
        ("token_scores_json", ctypes.c_char_p),
        ("voice_embedding_cache_capacity", ctypes.c_int32),
    ]


class SherpaOnnxOfflineTtsSupertonicModelConfig(ctypes.Structure):
    _fields_ = [
        ("duration_predictor", ctypes.c_char_p),
        ("text_encoder", ctypes.c_char_p),
        ("vector_estimator", ctypes.c_char_p),
        ("vocoder", ctypes.c_char_p),
        ("tts_json", ctypes.c_char_p),
        ("unicode_indexer", ctypes.c_char_p),
        ("voice_style", ctypes.c_char_p),
    ]


class SherpaOnnxOfflineTtsModelConfig(ctypes.Structure):
    _fields_ = [
        ("vits", SherpaOnnxOfflineTtsVitsModelConfig),
        ("num_threads", ctypes.c_int32),
        ("debug", ctypes.c_int32),
        ("provider", ctypes.c_char_p),
        ("matcha", SherpaOnnxOfflineTtsMatchaModelConfig),
        ("kokoro", SherpaOnnxOfflineTtsKokoroModelConfig),
        ("kitten", SherpaOnnxOfflineTtsKittenModelConfig),
        ("zipvoice", SherpaOnnxOfflineTtsZipvoiceModelConfig),
        ("pocket", SherpaOnnxOfflineTtsPocketModelConfig),
        ("supertonic", SherpaOnnxOfflineTtsSupertonicModelConfig),
    ]


class SherpaOnnxOfflineTtsConfig(ctypes.Structure):
    _fields_ = [
        ("model", SherpaOnnxOfflineTtsModelConfig),
        ("rule_fsts", ctypes.c_char_p),
        ("max_num_sentences", ctypes.c_int32),
        ("rule_fars", ctypes.c_char_p),
        ("silence_scale", ctypes.c_float),
    ]


class SherpaOnnxGeneratedAudio(ctypes.Structure):
    _fields_ = [
        ("samples", ctypes.POINTER(ctypes.c_float)),
        ("n", ctypes.c_int32),
        ("sample_rate", ctypes.c_int32),
    ]


class SherpaOnnxGenerationConfig(ctypes.Structure):
    _fields_ = [
        ("silence_scale", ctypes.c_float),
        ("speed", ctypes.c_float),
        ("sid", ctypes.c_int32),
        ("reference_audio", ctypes.POINTER(ctypes.c_float)),
        ("reference_audio_len", ctypes.c_int32),
        ("reference_sample_rate", ctypes.c_int32),
        ("reference_text", ctypes.c_char_p),
        ("num_steps", ctypes.c_int32),
        ("extra", ctypes.c_char_p),
        ("phoneme_codepoints", ctypes.POINTER(ctypes.c_int32)),
        ("phoneme_codepoints_lens", ctypes.POINTER(ctypes.c_int32)),
        ("phoneme_codepoints_num_sentences", ctypes.c_int32),
        ("tokens", ctypes.POINTER(ctypes.c_char_p)),
        ("tokens_lens", ctypes.POINTER(ctypes.c_int32)),
        ("tokens_num_sentences", ctypes.c_int32),
    ]


SHERPA_PROGRESS_CALLBACK = ctypes.CFUNCTYPE(
    ctypes.c_int32,
    ctypes.POINTER(ctypes.c_float),
    ctypes.c_int32,
    ctypes.c_float,
    ctypes.c_void_p,
)


@dataclass(frozen=True)
class TtsAudioChunk:
    """Incremental PCM16 audio chunk delivered to an async streaming consumer."""

    pcm16_bytes: bytes
    sample_rate: int
    n_samples: int
    duration_seconds: float
    chunk_index: int
    native_callback_ms: float
    consumer_available_ms: float


@dataclass(frozen=True)
class TtsSynthesisResult:
    """In-memory synthesis result returned by SherpaOnnxTtsEngine."""

    wav_bytes: bytes
    duration_seconds: float
    sample_rate: int
    n_samples: int
    first_callback_ms: float
    total_ms: float
    callback_count: int
    normalized_text: str


def encode_pcm16_bytes_in_memory(samples_ptr: Any, n_samples: int, sample_rate: int) -> bytes:
    """Copy float32 samples [-1, 1] into a mutable PCM16 bytearray, convert to bytes, and zeroize."""
    if n_samples <= 0 or sample_rate <= 0:
        raise ValidationError(f"Invalid native TTS audio output: n_samples={n_samples}, sample_rate={sample_rate}.")

    pcm_buf = bytearray(n_samples * 2)
    try:
        for i in range(n_samples):
            val = max(-1.0, min(1.0, float(samples_ptr[i])))
            iv = int(val * 32767.0)
            pcm_buf[2 * i] = iv & 0xFF
            pcm_buf[2 * i + 1] = (iv >> 8) & 0xFF
        return bytes(pcm_buf)
    finally:
        zeroize_bytearray(pcm_buf)


def find_lexicon_oov_tokens(normalized_text: str, lexicon_words: set[str]) -> list[str]:
    """Return alphabetic/alphanumeric tokens in normalized_text absent from lexicon_words."""
    tokens = re.findall(r"[A-Za-z0-9']+", normalized_text)
    oov: list[str] = []
    for tok in tokens:
        low = tok.lower().strip("'")
        if low and low not in lexicon_words:
            oov.append(tok)
    return oov


def _bind_sherpa_c_api(lib: Any) -> None:
    """Attach pointer-safe argtypes and restypes to sherpa-onnx C-API symbols."""
    lib.SherpaOnnxCreateOfflineTts.argtypes = [ctypes.POINTER(SherpaOnnxOfflineTtsConfig)]
    lib.SherpaOnnxCreateOfflineTts.restype = ctypes.c_void_p
    lib.SherpaOnnxDestroyOfflineTts.argtypes = [ctypes.c_void_p]
    lib.SherpaOnnxDestroyOfflineTts.restype = None
    lib.SherpaOnnxOfflineTtsSampleRate.argtypes = [ctypes.c_void_p]
    lib.SherpaOnnxOfflineTtsSampleRate.restype = ctypes.c_int32
    lib.SherpaOnnxOfflineTtsNumSpeakers.argtypes = [ctypes.c_void_p]
    lib.SherpaOnnxOfflineTtsNumSpeakers.restype = ctypes.c_int32
    lib.SherpaOnnxOfflineTtsGenerateWithConfig.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.POINTER(SherpaOnnxGenerationConfig),
        SHERPA_PROGRESS_CALLBACK,
        ctypes.c_void_p,
    ]
    lib.SherpaOnnxOfflineTtsGenerateWithConfig.restype = ctypes.POINTER(SherpaOnnxGeneratedAudio)
    lib.SherpaOnnxDestroyOfflineTtsGeneratedAudio.argtypes = [ctypes.POINTER(SherpaOnnxGeneratedAudio)]
    lib.SherpaOnnxDestroyOfflineTtsGeneratedAudio.restype = None


def encode_pcm16_wav_in_memory(samples_ptr: Any, n_samples: int, sample_rate: int) -> bytes:
    """Convert float32 samples [-1, 1] into a mono 16-bit PCM RIFF/WAVE payload in RAM.

    The intermediate mutable PCM bytearray is zeroized in a finally block on all exits.
    """
    if n_samples <= 0 or sample_rate <= 0:
        raise ValidationError(f"Invalid native TTS audio output: n_samples={n_samples}, sample_rate={sample_rate}.")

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
        zeroize_bytearray(pcm_buf)


class SherpaOnnxTtsEngine:
    """Internal CPU-only sherpa-onnx VITS TTS engine with deterministic resource lifecycle."""

    def __init__(
        self,
        runtime_dir: str | Path,
        model_path: str | Path,
        lexicon_path: str | Path,
        tokens_path: str | Path,
        *,
        num_threads: int = 2,
        max_num_sentences: int = 1,
        cdll_loader: Callable[[str], Any] | None = None,
    ) -> None:
        self._runtime_dir = Path(runtime_dir).resolve()
        self._model_path = Path(model_path).resolve()
        self._lexicon_path = Path(lexicon_path).resolve()
        self._tokens_path = Path(tokens_path).resolve()

        if not (MIN_TTS_THREADS <= num_threads <= MAX_TTS_THREADS):
            raise ValidationError(
                f"num_threads must be between {MIN_TTS_THREADS} and {MAX_TTS_THREADS}, got {num_threads}."
            )
        self._num_threads = int(num_threads)
        self._max_num_sentences = max(1, int(max_num_sentences))

        dll_path = self._runtime_dir / "sherpa-onnx-c-api.dll"
        for label, p in (
            ("runtime DLL", dll_path),
            ("model", self._model_path),
            ("lexicon", self._lexicon_path),
            ("tokens", self._tokens_path),
        ):
            if not p.is_file():
                raise ValidationError(f"Missing sherpa-onnx {label} artifact: '{p}'.")

        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._closing = False
        self._active_stream_stops: set[threading.Event] = set()
        self._dll_dir_handle: Any = None
        if hasattr(os, "add_dll_directory"):
            self._dll_dir_handle = os.add_dll_directory(str(self._runtime_dir))

        loader = cdll_loader or ctypes.CDLL
        try:
            self._lib = loader(str(dll_path))
            _bind_sherpa_c_api(self._lib)
            # Keep encoded byte strings alive for the lifetime of the config/engine.
            self._c_model = str(self._model_path).encode("utf-8")
            self._c_lexicon = str(self._lexicon_path).encode("utf-8")
            self._c_tokens = str(self._tokens_path).encode("utf-8")
            self._c_provider = b"cpu"

            cfg = SherpaOnnxOfflineTtsConfig()
            cfg.model.vits.model = self._c_model
            cfg.model.vits.lexicon = self._c_lexicon
            cfg.model.vits.tokens = self._c_tokens
            cfg.model.vits.data_dir = None
            cfg.model.vits.noise_scale = 0.667
            cfg.model.vits.noise_scale_w = 0.8
            cfg.model.vits.length_scale = 1.0
            cfg.model.num_threads = self._num_threads
            cfg.model.debug = 0
            cfg.model.provider = self._c_provider
            cfg.max_num_sentences = self._max_num_sentences
            cfg.silence_scale = 0.2

            self._tts_ptr = self._lib.SherpaOnnxCreateOfflineTts(ctypes.byref(cfg))
            if not self._tts_ptr:
                raise ValidationError("SherpaOnnxCreateOfflineTts failed to initialize the VITS model.")

            self.sample_rate = int(self._lib.SherpaOnnxOfflineTtsSampleRate(self._tts_ptr))
            self.num_speakers = int(self._lib.SherpaOnnxOfflineTtsNumSpeakers(self._tts_ptr))
            if self.sample_rate <= 0:
                raise ValidationError(f"Invalid TTS sample_rate reported by native runtime: {self.sample_rate}.")
        except Exception:
            self.close()
            raise

    def _validate_synthesis_params(
        self,
        text: str,
        *,
        speaker_id: int,
        speed: float,
        normalize: bool = True,
    ) -> str:
        if not isinstance(speaker_id, int) or isinstance(speaker_id, bool) or speaker_id < 0:
            raise ValidationError(f"speaker_id must be a non-negative integer, got {speaker_id!r}.")
        num_speakers = getattr(self, "num_speakers", 0)
        if num_speakers > 0 and speaker_id >= num_speakers:
            raise ValidationError(
                f"speaker_id {speaker_id} is out of range for loaded model (num_speakers={num_speakers})."
            )
        if isinstance(speed, bool) or not isinstance(speed, (int, float)):
            raise ValidationError(f"TTS speed must be a finite number, got {speed!r}.")
        if isinstance(speed, float) and not math.isfinite(speed):
            raise ValidationError(f"TTS speed must be a finite number, got {speed!r}.")
        if speed < MIN_TTS_SPEED or speed > MAX_TTS_SPEED:
            raise ValidationError(f"TTS speed must be between {MIN_TTS_SPEED} and {MAX_TTS_SPEED}, got {speed}.")
        if not isinstance(text, str):
            raise ValidationError("TTS input text must be a string.")
        if "\x00" in text:
            raise ValidationError("TTS input text contains NUL bytes.")
        if len(text.strip()) > MAX_TTS_TEXT_CHARS:
            raise ValidationError(f"TTS input text exceeds maximum length of {MAX_TTS_TEXT_CHARS} characters.")
        spoken_text = normalize_tts_text(text) if normalize else text.strip()
        if not spoken_text:
            raise ValidationError("TTS input text must be a non-empty string.")
        return spoken_text

    def _acquire_lock_cancellable(self, is_stopped: Callable[[], bool]) -> bool:
        while not is_stopped():
            if self._lock.acquire(timeout=0.05):
                return True
        return False

    def synthesize(
        self,
        text: str,
        *,
        speaker_id: int = 0,
        speed: float = 1.0,
        cancel_event: threading.Event | None = None,
        normalize: bool = True,
    ) -> TtsSynthesisResult:
        """Synchronously synthesize speech in memory with deterministic cleanup."""
        if cancel_event is not None and cancel_event.is_set():
            raise ValidationError("TTS synthesis cancelled before execution.")

        spoken_text = self._validate_synthesis_params(text, speaker_id=speaker_id, speed=speed, normalize=normalize)
        text_bytes = spoken_text.encode("utf-8")

        with self._lock:
            if self._closing or not self._tts_ptr:
                raise ValidationError("SherpaOnnxTtsEngine is closed.")
            if cancel_event is not None and cancel_event.is_set():
                raise ValidationError("TTS synthesis cancelled before native call.")

            t_start = time.perf_counter()
            cb_state: dict[str, Any] = {"first_ms": None, "count": 0, "cancelled": False}

            @SHERPA_PROGRESS_CALLBACK
            def _progress_cb(_samples: Any, _n: int, _p: float, _arg: Any) -> int:
                if cb_state["first_ms"] is None:
                    cb_state["first_ms"] = (time.perf_counter() - t_start) * 1000.0
                cb_state["count"] += 1
                if cancel_event is not None and cancel_event.is_set():
                    cb_state["cancelled"] = True
                    return 0
                return 1

            gcfg = SherpaOnnxGenerationConfig()
            gcfg.silence_scale = 0.2
            gcfg.speed = float(speed)
            gcfg.sid = int(speaker_id)

            audio_ptr = None
            try:
                audio_ptr = self._lib.SherpaOnnxOfflineTtsGenerateWithConfig(
                    self._tts_ptr,
                    text_bytes,
                    ctypes.byref(gcfg),
                    _progress_cb,
                    None,
                )
                total_ms = (time.perf_counter() - t_start) * 1000.0
                if cb_state["cancelled"] or (cancel_event is not None and cancel_event.is_set()):
                    raise ValidationError("TTS synthesis cancelled during generation.")
                if not audio_ptr:
                    raise ValidationError("sherpa-onnx native synthesis returned NULL.")

                n_samples = int(audio_ptr.contents.n)
                out_sr = int(audio_ptr.contents.sample_rate)
                wav_bytes = encode_pcm16_wav_in_memory(audio_ptr.contents.samples, n_samples, out_sr)
                first_ms = cb_state["first_ms"] if cb_state["first_ms"] is not None else total_ms
                return TtsSynthesisResult(
                    wav_bytes=wav_bytes,
                    duration_seconds=n_samples / float(out_sr),
                    sample_rate=out_sr,
                    n_samples=n_samples,
                    first_callback_ms=first_ms,
                    total_ms=total_ms,
                    callback_count=cb_state["count"],
                    normalized_text=spoken_text,
                )
            finally:
                if audio_ptr:
                    self._lib.SherpaOnnxDestroyOfflineTtsGeneratedAudio(audio_ptr)

    async def synthesize_async(
        self,
        text: str,
        *,
        speaker_id: int = 0,
        speed: float = 1.0,
        cancel_event: threading.Event | None = None,
        normalize: bool = True,
    ) -> TtsSynthesisResult:
        """Run native synthesis on a worker thread without mutating caller's cancel_event."""
        local_stop = threading.Event()

        class _CombinedStopSignal:
            def is_set(self) -> bool:
                return local_stop.is_set() or (cancel_event is not None and cancel_event.is_set())

            def set(self) -> None:
                local_stop.set()

        op_stop: Any = _CombinedStopSignal()
        task = asyncio.create_task(
            asyncio.to_thread(
                self.synthesize,
                text,
                speaker_id=speaker_id,
                speed=speed,
                cancel_event=op_stop,
                normalize=normalize,
            )
        )
        done = asyncio.Event()
        task.add_done_callback(lambda _t: done.set())
        cancelled = False
        while not task.done():
            try:
                await done.wait()
            except asyncio.CancelledError:
                cancelled = True
                local_stop.set()
        if cancelled:
            if not task.cancelled():
                _ = task.exception()
            raise asyncio.CancelledError()
        return task.result()

    def close(self) -> None:
        """Signal any active streams to stop, then release native and DLL handles."""
        with self._state_lock:
            self._closing = True
            active_stops = list(self._active_stream_stops)
        for stop_ev in active_stops:
            stop_ev.set()
        with self._lock:
            tts_ptr = getattr(self, "_tts_ptr", None)
            self._tts_ptr = None
            if tts_ptr and getattr(self, "_lib", None) is not None:
                self._lib.SherpaOnnxDestroyOfflineTts(tts_ptr)
            handle = getattr(self, "_dll_dir_handle", None)
            self._dll_dir_handle = None
            if handle is not None and hasattr(handle, "close"):
                handle.close()

    async def synthesize_stream_async(
        self,
        text: str,
        *,
        speaker_id: int = 0,
        speed: float = 1.0,
        cancel_event: threading.Event | None = None,
        max_clause_chars: int = 90,
        max_queue_size: int = 4,
    ) -> AsyncIterator[TtsAudioChunk]:
        """Clause-granular async streaming of PCM16 chunks via a bounded queue.

        Synthesizes one normalized clause per native
        ``SherpaOnnxOfflineTtsGenerateWithConfig`` call. Native progress
        callbacks copy samples into application-owned memory before returning,
        and each callback or clause fallback increments ``chunk_index``
        monotonically.
        """
        if isinstance(max_clause_chars, bool) or not isinstance(max_clause_chars, int) or max_clause_chars < 1:
            raise ValidationError(f"max_clause_chars must be a positive integer, got {max_clause_chars!r}.")
        if isinstance(max_queue_size, bool) or not isinstance(max_queue_size, int) or max_queue_size < 1:
            raise ValidationError(f"max_queue_size must be a positive integer, got {max_queue_size!r}.")
        if cancel_event is not None and cancel_event.is_set():
            raise ValidationError("TTS synthesis cancelled before execution.")

        normalized = self._validate_synthesis_params(text, speaker_id=speaker_id, speed=speed, normalize=True)
        clauses = split_tts_clauses(normalized, max_clause_chars=max_clause_chars)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[TtsAudioChunk | Exception | None] = asyncio.Queue(maxsize=max_queue_size + 2)
        slots = threading.Semaphore(max_queue_size)
        stream_stop = threading.Event()
        with self._state_lock:
            if self._closing or not self._tts_ptr:
                raise ValidationError("SherpaOnnxTtsEngine is closed.")
            self._active_stream_stops.add(stream_stop)
        t_start = time.perf_counter()

        def _is_stopped() -> bool:
            return stream_stop.is_set() or (cancel_event is not None and cancel_event.is_set())

        def _put_item(item: TtsAudioChunk | Exception | None) -> bool:
            while not _is_stopped():
                if slots.acquire(timeout=0.05):
                    loop.call_soon_threadsafe(queue.put_nowait, item)
                    return True
            return False

        def _worker() -> None:
            chunk_idx = 0
            stopped_by_close = False
            try:
                for clause in clauses:
                    if _is_stopped():
                        break
                    clause_bytes = clause.encode("utf-8")
                    if not self._acquire_lock_cancellable(_is_stopped):
                        stopped_by_close = self._closing and not consumer_closed
                        break
                    try:
                        if _is_stopped():
                            stopped_by_close = self._closing and not consumer_closed
                            break
                        if self._closing or not self._tts_ptr:
                            raise ValidationError("SherpaOnnxTtsEngine is closed.")
                        cb_state: dict[str, Any] = {"native_ms": None, "emitted": False, "cancelled": False}

                        @SHERPA_PROGRESS_CALLBACK
                        def _cb(samples_ptr: Any, n: int, _p: float, _arg: Any) -> int:
                            nonlocal chunk_idx
                            if cb_state["native_ms"] is None:
                                cb_state["native_ms"] = (time.perf_counter() - t_start) * 1000.0
                            if _is_stopped():
                                cb_state["cancelled"] = True
                                return 0
                            if n > 0 and samples_ptr:
                                pcm = encode_pcm16_bytes_in_memory(samples_ptr, int(n), self.sample_rate)
                                chunk = TtsAudioChunk(
                                    pcm16_bytes=pcm,
                                    sample_rate=self.sample_rate,
                                    n_samples=int(n),
                                    duration_seconds=int(n) / float(self.sample_rate),
                                    chunk_index=chunk_idx,
                                    native_callback_ms=float(cb_state["native_ms"]),
                                    consumer_available_ms=0.0,
                                )
                                if _put_item(chunk):
                                    chunk_idx += 1
                                    cb_state["emitted"] = True
                                return 0 if _is_stopped() else 1
                            return 1

                        gcfg = SherpaOnnxGenerationConfig()
                        gcfg.silence_scale = 0.2
                        gcfg.speed = float(speed)
                        gcfg.sid = int(speaker_id)
                        audio_ptr = None
                        try:
                            audio_ptr = self._lib.SherpaOnnxOfflineTtsGenerateWithConfig(
                                self._tts_ptr,
                                clause_bytes,
                                ctypes.byref(gcfg),
                                _cb,
                                None,
                            )
                            if cb_state["cancelled"] or _is_stopped():
                                stopped_by_close = self._closing and not consumer_closed
                                break
                            if not audio_ptr:
                                raise ValidationError("sherpa-onnx native synthesis returned NULL.")
                            if not cb_state["emitted"]:
                                n_samp = int(audio_ptr.contents.n)
                                out_sr = int(audio_ptr.contents.sample_rate)
                                pcm = encode_pcm16_bytes_in_memory(audio_ptr.contents.samples, n_samp, out_sr)
                                if _put_item(
                                    TtsAudioChunk(
                                        pcm16_bytes=pcm,
                                        sample_rate=out_sr,
                                        n_samples=n_samp,
                                        duration_seconds=n_samp / float(out_sr),
                                        chunk_index=chunk_idx,
                                        native_callback_ms=(time.perf_counter() - t_start) * 1000.0,
                                        consumer_available_ms=0.0,
                                    )
                                ):
                                    chunk_idx += 1
                        finally:
                            if audio_ptr:
                                self._lib.SherpaOnnxDestroyOfflineTtsGeneratedAudio(audio_ptr)
                    finally:
                        self._lock.release()
                if stopped_by_close:
                    loop.call_soon_threadsafe(
                        queue.put_nowait,
                        ValidationError("SherpaOnnxTtsEngine was closed during streaming synthesis."),
                    )
                elif cancel_event is not None and cancel_event.is_set() and not consumer_closed:
                    loop.call_soon_threadsafe(
                        queue.put_nowait,
                        ValidationError("TTS synthesis cancelled during generation."),
                    )
            except Exception as exc:
                if not consumer_closed:
                    loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        consumer_closed = False
        propagating_cancel = False
        worker_fut = asyncio.create_task(asyncio.to_thread(_worker))
        try:
            while True:
                item = await queue.get()
                if item is None:
                    if cancel_event is not None and cancel_event.is_set() and not consumer_closed:
                        raise ValidationError("TTS synthesis cancelled during generation.")
                    break
                slots.release()
                if isinstance(item, Exception):
                    raise item
                if cancel_event is not None and cancel_event.is_set() and not consumer_closed:
                    raise ValidationError("TTS synthesis cancelled during generation.")
                yield TtsAudioChunk(
                    pcm16_bytes=item.pcm16_bytes,
                    sample_rate=item.sample_rate,
                    n_samples=item.n_samples,
                    duration_seconds=item.duration_seconds,
                    chunk_index=item.chunk_index,
                    native_callback_ms=item.native_callback_ms,
                    consumer_available_ms=(time.perf_counter() - t_start) * 1000.0,
                )
        except asyncio.CancelledError:
            propagating_cancel = True
            consumer_closed = True
            stream_stop.set()
            raise
        finally:
            consumer_closed = True
            stream_stop.set()
            with self._state_lock:
                self._active_stream_stops.discard(stream_stop)
            pending_cancel: asyncio.CancelledError | None = None
            while not worker_fut.done():
                try:
                    await asyncio.shield(worker_fut)
                except asyncio.CancelledError as exc:
                    pending_cancel = exc
                except Exception:
                    break
            if pending_cancel is not None and not propagating_cancel:
                raise pending_cancel

    def __enter__(self) -> SherpaOnnxTtsEngine:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
