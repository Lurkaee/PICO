"""P11.5 Contextual Desktop Perception subsystem."""

from pico.perception.desktop.capture import (
    BaseDesktopCapturer,
    CaptureCancelledError,
    CaptureConcurrencyError,
    CapturedFrame,
    DesktopCaptureError,
    OversizedFrameError,
    Win32DesktopCapturer,
    WindowAccessDeniedError,
    WindowFocusChangedError,
    WindowUnavailableError,
    zeroize_bytearray,
)
from pico.perception.desktop.classification import resolve_desktop_observation_classification
from pico.perception.desktop.intent import (
    CaptureMode,
    NativeIndicatorState,
    ObservationIntent,
    ObservationIntentManager,
)
from pico.perception.desktop.ocr import (
    BaseDesktopOcrEngine,
    OcrResult,
    WindowsWinRtOcrEngine,
    validate_image_payload_bytes,
)

__all__ = [
    "BaseDesktopCapturer",
    "BaseDesktopOcrEngine",
    "CaptureCancelledError",
    "CaptureConcurrencyError",
    "CaptureMode",
    "CapturedFrame",
    "DesktopCaptureError",
    "ObservationIntent",
    "ObservationIntentManager",
    "OcrResult",
    "OversizedFrameError",
    "Win32DesktopCapturer",
    "WindowAccessDeniedError",
    "WindowFocusChangedError",
    "WindowUnavailableError",
    "WindowsWinRtOcrEngine",
    "resolve_desktop_observation_classification",
    "validate_image_payload_bytes",
    "zeroize_bytearray",
]
