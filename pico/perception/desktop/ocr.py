"""Local CPU-only OCR extraction for P11.5 Desktop Perception (zero disk persistence, zero VRAM)."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable

from pico.core.config import settings
from pico.core.errors import ValidationError
from pico.perception.desktop.capture import CaptureCancelledError

_WINRT_OCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$bytes = $null
$msIn = $null
$ras = $null
$writer = $null
$decoder = $null
$sbmp = $null
try {
    $inStream = [Console]::OpenStandardInput()
    $msIn = New-Object System.IO.MemoryStream
    $inStream.CopyTo($msIn)
    $bytes = $msIn.ToArray()
    if ($null -eq $bytes -or $bytes.Length -eq 0) {
        throw 'Empty image payload'
    }
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
    [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
    [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    function Await-WinRt($WinRtTask, $ResultType) {
        $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
        $netTask = $asTask.Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        $netTask.Result
    }

    $ras = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
    $writer = New-Object Windows.Storage.Streams.DataWriter($ras)
    $writer.WriteBytes($bytes)
    Await-WinRt ($writer.StoreAsync()) ([uint32]) | Out-Null
    $ras.Seek(0)
    $decoder = Await-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $sbmp = Await-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if ($null -eq $ocr) {
        throw 'Windows.Media.Ocr.OcrEngine unavailable for current user profile languages'
    }
    $res = Await-WinRt ($ocr.RecognizeAsync($sbmp)) ([Windows.Media.Ocr.OcrResult])
    $out = @{ text = $res.Text; lang = $ocr.RecognizerLanguage.LanguageTag }
    $out | ConvertTo-Json -Compress
} finally {
    if ($null -ne $bytes) { [Array]::Clear($bytes, 0, $bytes.Length) }
    if ($null -ne $sbmp) { $sbmp.Dispose() }
    if ($null -ne $writer) { $writer.Dispose() }
    if ($null -ne $ras) { $ras.Dispose() }
    if ($null -ne $msIn) { $msIn.Dispose() }
}
"""


@dataclass
class OcrResult:
    """Structured result from local OCR extraction.

    confidence is None and confidence_available is False whenever the underlying
    OCR runtime (such as Windows.Media.Ocr.OcrResult) does not emit a calibrated
    confidence score. Unknown confidence is never fabricated as 0.0 or a constant.
    """

    text: str
    engine_name: str
    available: bool
    confidence: float | None = None
    confidence_available: bool = False
    truncated: bool = False
    error: str | None = None


def validate_image_payload_bytes(
    image_bytes: bytes | bytearray,
    image_format: str = "bmp",
    max_bytes: int | None = None,
    max_dimension: int | None = None,
) -> tuple[int, int]:
    """Validate image payload size, header signature, and dimensions without disk writes."""
    limit_bytes = max_bytes or settings.VISION_MAX_IMAGE_BYTES
    limit_dim = max_dimension or settings.VISION_MAX_DIMENSION

    if not image_bytes:
        raise ValidationError("Image payload is empty.")
    if len(image_bytes) > limit_bytes:
        raise ValidationError(
            f"Image size ({len(image_bytes)} bytes) exceeds limit of {limit_bytes} bytes."
        )

    fmt = (image_format or "").strip().lower()
    raw = bytes(image_bytes[:64])

    if fmt == "bmp" or raw.startswith(b"BM"):
        if len(image_bytes) < 26 or not raw.startswith(b"BM"):
            raise ValidationError("Malformed BMP image header.")
        width, height = struct.unpack("<ii", image_bytes[18:26])
        height = abs(height)
    elif fmt == "png" or raw.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(image_bytes) < 24 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValidationError("Malformed PNG image header.")
        width, height = struct.unpack(">II", image_bytes[16:24])
    elif fmt in ("jpg", "jpeg") or raw.startswith(b"\xff\xd8"):
        if len(image_bytes) < 12 or not raw.startswith(b"\xff\xd8"):
            raise ValidationError("Malformed JPEG image header.")
        width, height = _parse_jpeg_dimensions(image_bytes)
    else:
        raise ValidationError(f"Unsupported or malformed image payload format: '{image_format}'.")

    if width <= 0 or height <= 0:
        raise ValidationError(f"Invalid image dimensions: {width}x{height}.")
    if width > limit_dim or height > limit_dim:
        raise ValidationError(
            f"Image dimensions ({width}x{height}) exceed maximum allowed {limit_dim}px."
        )
    return width, height


def _parse_jpeg_dimensions(data: bytes | bytearray) -> tuple[int, int]:
    idx = 2
    data_len = len(data)
    while idx < data_len - 8:
        if data[idx] == 0xFF:
            marker = data[idx + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                h, w = struct.unpack(">HH", data[idx + 5 : idx + 9])
                return w, h
            if marker in (0xD8, 0xD9, 0x00):
                idx += 2
                continue
            length = struct.unpack(">H", data[idx + 2 : idx + 4])[0]
            if length < 2:
                break
            idx += 2 + length
        else:
            idx += 1
    raise ValidationError("Malformed JPEG image: SOF dimension marker not found.")


class BaseDesktopOcrEngine(ABC):
    """Abstract interface for local CPU-only OCR engines."""

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if local OCR runtime is available."""

    @abstractmethod
    def get_engine_name(self) -> str:
        """Return human-readable OCR engine identifier."""

    @abstractmethod
    def extract_text(
        self,
        image_bytes: bytes | bytearray,
        image_format: str = "bmp",
        max_chars: int = 4096,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> OcrResult:
        """Extract visible text from an in-memory image buffer."""


class WindowsWinRtOcrEngine(BaseDesktopOcrEngine):
    """Local CPU OCR using Windows 11 built-in Windows.Media.Ocr.OcrEngine via binary stdin pipe.

    Transports raw image bytes over binary stdin without Python Base64 string copies,
    monitors cancellation while the subprocess is running, zero disk writes, zero VRAM.
    """

    def __init__(self, timeout_seconds: float = 10.0, poll_interval_seconds: float = 0.05) -> None:
        self.timeout_seconds = timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds

    def is_available(self) -> bool:
        return sys.platform == "win32" and shutil.which("powershell") is not None

    def get_engine_name(self) -> str:
        return "windows_winrt_ocr"

    def _spawn_ocr_process(self) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _WINRT_OCR_SCRIPT,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def extract_text(
        self,
        image_bytes: bytes | bytearray,
        image_format: str = "bmp",
        max_chars: int = 4096,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> OcrResult:
        validate_image_payload_bytes(image_bytes, image_format=image_format)

        if is_cancelled and is_cancelled():
            raise CaptureCancelledError("Desktop perception cancelled before OCR execution.")

        if not self.is_available():
            return OcrResult(
                text="",
                engine_name=self.get_engine_name(),
                available=False,
                confidence=None,
                confidence_available=False,
                error="Windows WinRT OCR runtime is unavailable on this host.",
            )

        proc = self._spawn_ocr_process()
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        stdout_errors: list[Exception] = []
        stderr_errors: list[Exception] = []
        abort_write = threading.Event()

        def _drain_stream(stream, target: list[bytes], err_target: list[Exception]) -> None:
            if stream is None:
                return
            try:
                target.append(stream.read())
            except Exception as exc:
                err_target.append(exc)

        def _write_stdin() -> None:
            if proc.stdin is None:
                return
            try:
                with memoryview(image_bytes) as mv:
                    chunk_size = 65536
                    for offset in range(0, len(mv), chunk_size):
                        if abort_write.is_set():
                            break
                        proc.stdin.write(mv[offset : offset + chunk_size])
                proc.stdin.close()
            except BrokenPipeError:
                pass
            except Exception:
                pass

        stdin_thread = threading.Thread(target=_write_stdin, daemon=True)
        stdout_thread = threading.Thread(
            target=_drain_stream, args=(proc.stdout, stdout_chunks, stdout_errors), daemon=True
        )
        stderr_thread = threading.Thread(
            target=_drain_stream, args=(proc.stderr, stderr_chunks, stderr_errors), daemon=True
        )
        stdin_thread.start()
        stdout_thread.start()
        stderr_thread.start()

        stdout_bytes = b""
        stderr_bytes = b""
        readers_timed_out = False
        try:
            deadline = time.monotonic() + self.timeout_seconds
            while proc.poll() is None:
                if is_cancelled and is_cancelled():
                    abort_write.set()
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    raise CaptureCancelledError("Desktop perception cancelled during OCR execution.")
                if time.monotonic() >= deadline:
                    abort_write.set()
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    return OcrResult(
                        text="",
                        engine_name=self.get_engine_name(),
                        available=False,
                        confidence=None,
                        confidence_available=False,
                        error="Local WinRT OCR timed out.",
                    )
                time.sleep(self.poll_interval_seconds)

            if is_cancelled and is_cancelled():
                abort_write.set()
                raise CaptureCancelledError("Desktop perception cancelled immediately after OCR.")

            stdin_thread.join(timeout=1.0)
            stdout_thread.join(timeout=min(1.5, max(0.2, self.timeout_seconds)))
            stderr_thread.join(timeout=min(1.5, max(0.2, self.timeout_seconds)))
            if stdout_thread.is_alive() or stderr_thread.is_alive():
                readers_timed_out = True
            else:
                stdout_bytes = b"".join(stdout_chunks)
                stderr_bytes = b"".join(stderr_chunks)
        finally:
            abort_write.set()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except Exception:
                        pass
            stdin_thread.join(timeout=1.0)
            if stdin_thread.is_alive():
                if proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    except Exception:
                        pass
                stdin_thread.join(timeout=1.0)
            stdout_thread.join(timeout=0.5)
            stderr_thread.join(timeout=0.5)

        if stdin_thread.is_alive():
            return OcrResult(
                text="",
                engine_name=self.get_engine_name(),
                available=False,
                confidence=None,
                confidence_available=False,
                error="OCR stdin writer did not terminate before frame cleanup.",
            )

        if readers_timed_out or stdout_thread.is_alive() or stderr_thread.is_alive():
            return OcrResult(
                text="",
                engine_name=self.get_engine_name(),
                available=False,
                confidence=None,
                confidence_available=False,
                error="OCR stream reader did not terminate within bounded deadline.",
            )

        if proc.returncode != 0:
            err = (stderr_bytes or stdout_bytes or b"WinRT OCR invocation failed").decode(
                "utf-8", errors="replace"
            ).strip()
            return OcrResult(
                text="",
                engine_name=self.get_engine_name(),
                available=False,
                confidence=None,
                confidence_available=False,
                error=err[:300],
            )

        if stdout_errors:
            return OcrResult(
                text="",
                engine_name=self.get_engine_name(),
                available=False,
                confidence=None,
                confidence_available=False,
                error=f"OCR stdout read failed: {stdout_errors[0]}",
            )

        raw_stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
        if not raw_stdout:
            return OcrResult(
                text="",
                engine_name=self.get_engine_name(),
                available=False,
                confidence=None,
                confidence_available=False,
                error="OCR process exited without producing output.",
            )

        try:
            parsed = json.loads(raw_stdout)
            if not isinstance(parsed, dict):
                raise ValueError("OCR output JSON must be an object.")
            raw_text = str(parsed.get("text") or "").strip()
        except Exception as exc:
            return OcrResult(
                text="",
                engine_name=self.get_engine_name(),
                available=False,
                confidence=None,
                confidence_available=False,
                error=f"Malformed OCR output: {exc}",
            )

        truncated = len(raw_text) > max_chars
        bounded_text = raw_text[:max_chars] if truncated else raw_text
        return OcrResult(
            text=bounded_text,
            engine_name=self.get_engine_name(),
            available=True,
            confidence=None,  # Windows.Media.Ocr.OcrResult does not provide a calibrated confidence score
            confidence_available=False,
            truncated=truncated,
        )
