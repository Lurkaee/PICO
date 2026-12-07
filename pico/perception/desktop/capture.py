"""Ephemeral, bounded Win32 active-window desktop capture with active buffer zeroization."""

from __future__ import annotations

import ctypes
import struct
import sys
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable

from pico.core.config import settings
from pico.core.errors import PicoError
from pico.perception.desktop.intent import CaptureMode


class DesktopCaptureError(PicoError):
    """Base error for desktop capture failures."""


class WindowUnavailableError(DesktopCaptureError):
    """Raised when no visible, non-minimized foreground window is available."""


class WindowFocusChangedError(DesktopCaptureError):
    """Raised when foreground window focus shifts during capture."""


class WindowAccessDeniedError(DesktopCaptureError):
    """Raised when target window cannot be captured (e.g. UIPI / elevated / protected)."""


class OversizedFrameError(DesktopCaptureError):
    """Raised when frame dimensions or byte size exceed strict hardware bounds."""


class CaptureCancelledError(DesktopCaptureError):
    """Raised when an in-flight capture is cancelled by the user."""


class CaptureConcurrencyError(DesktopCaptureError):
    """Raised when a capture is attempted while another capture lease is active."""


def zeroize_bytearray(buf: bytearray | None) -> bool:
    """Best-effort active memory overwrite of application-owned mutable bytearray.

    Note: Guarantees overwrite of the Python bytearray's backing buffer only;
    OS/DWM/WinRT internal buffers cannot be scrubbed from user space.
    """
    if buf is None:
        return True
    length = len(buf)
    if length == 0:
        return True
    try:
        raw_ptr = ctypes.addressof((ctypes.c_char * length).from_buffer(buf))
        ctypes.memset(raw_ptr, 0, length)
    except Exception:
        pass
    buf[:] = b"\x00" * length
    return all(b == 0 for b in buf)


@dataclass
class CapturedFrame:
    """Transient in-memory frame container. Must be zeroized immediately after OCR."""

    image_bytes: bytearray
    width: int
    height: int
    image_format: str = "bmp"
    capture_mode: CaptureMode = CaptureMode.ACTIVE_WINDOW
    window_title: str = ""
    process_name: str = ""
    zeroized: bool = False

    def dispose(self) -> bool:
        """Overwrite mutable frame buffer with 0x00 and mark disposed."""
        if self.zeroized:
            return True
        ok = zeroize_bytearray(self.image_bytes)
        self.image_bytes.clear()
        self.window_title = ""
        self.process_name = ""
        self.zeroized = ok
        return ok


class BaseDesktopCapturer(ABC):
    """Abstract desktop capturer allowing deterministic in-memory test doubles."""

    @abstractmethod
    def capture(
        self,
        capture_mode: CaptureMode = CaptureMode.ACTIVE_WINDOW,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> CapturedFrame:
        """Capture an authorized desktop surface into an ephemeral mutable buffer."""


def _build_bmp_24bit(width: int, height: int, bottom_up_bgr: bytes) -> bytearray:
    """Assemble an uncompressed 24-bit BMP in a mutable bytearray."""
    row_stride = ((width * 3 + 3) // 4) * 4
    pixel_bytes_len = row_stride * height
    file_size = 54 + pixel_bytes_len
    header = struct.pack(
        "<2sIHHI",
        b"BM",
        file_size,
        0,
        0,
        54,
    ) + struct.pack(
        "<IIIHHIIIIII",
        40,
        width,
        height,
        1,
        24,
        0,
        pixel_bytes_len,
        0,
        0,
        0,
        0,
    )
    buf = bytearray(file_size)
    buf[0:54] = header
    copy_len = min(len(bottom_up_bgr), pixel_bytes_len)
    buf[54 : 54 + copy_len] = bottom_up_bgr[:copy_len]
    return buf


class Win32DesktopCapturer(BaseDesktopCapturer):
    """Pure-ctypes Win32 active-window capturer with RAII GDI cleanup and bounds checks."""

    PW_CLIENTONLY = 0x00000001
    PW_RENDERFULLCONTENT = 0x00000002
    SRCCOPY = 0x00CC0020
    DIB_RGB_COLORS = 0

    def __init__(
        self,
        max_dimension_px: int | None = None,
        max_image_bytes: int | None = None,
    ) -> None:
        self.max_dimension_px = max_dimension_px or settings.VISION_MAX_DIMENSION
        self.max_image_bytes = max_image_bytes or settings.VISION_MAX_IMAGE_BYTES

    def capture(
        self,
        capture_mode: CaptureMode = CaptureMode.ACTIVE_WINDOW,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> CapturedFrame:
        if sys.platform != "win32":
            raise DesktopCaptureError("Win32DesktopCapturer is only supported on Windows.")

        if capture_mode != CaptureMode.ACTIVE_WINDOW:
            raise WindowAccessDeniedError(
                "Full-screen capture is not implemented in Win32DesktopCapturer; only active-window capture is supported."
            )

        if is_cancelled and is_cancelled():
            raise CaptureCancelledError("Desktop capture was cancelled before acquisition.")

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32

        # Best-effort Per-Monitor DPI Awareness v2 (-4)
        try:
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass

        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            raise WindowUnavailableError("No foreground window is currently active.")

        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            raise WindowUnavailableError("Active foreground window is minimized or not visible.")

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", ctypes.c_uint32),
                ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32),
                ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16),
                ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32),
                ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32),
                ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32),
            ]

        rect = RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            raise WindowAccessDeniedError("Failed to query active window client bounds.")

        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width <= 0 or height <= 0:
            raise WindowUnavailableError("Active window has empty client dimensions.")

        if width > self.max_dimension_px or height > self.max_dimension_px:
            raise OversizedFrameError(
                f"Active window dimensions ({width}x{height}) exceed limit of {self.max_dimension_px}px."
            )

        row_stride = ((width * 3 + 3) // 4) * 4
        estimated_bytes = 54 + row_stride * height
        if estimated_bytes > self.max_image_bytes:
            raise OversizedFrameError(
                f"Estimated frame size ({estimated_bytes} bytes) exceeds limit of {self.max_image_bytes} bytes."
            )

        title_len = user32.GetWindowTextLengthW(hwnd)
        title_buf = ctypes.create_unicode_buffer(title_len + 1)
        if title_len > 0:
            user32.GetWindowTextW(hwnd, title_buf, title_len + 1)
        window_title = title_buf.value

        # Focus-race guard immediately prior to raster acquisition
        if user32.GetForegroundWindow() != hwnd:
            raise WindowFocusChangedError("Foreground window focus changed prior to capture.")

        if is_cancelled and is_cancelled():
            raise CaptureCancelledError("Desktop capture cancelled before GDI allocation.")

        hdc_window = None
        mem_dc = None
        hbitmap = None
        old_obj = None
        raw_pixels: bytearray | None = None
        frame_buf: bytearray | None = None

        try:
            hdc_window = user32.GetDC(hwnd)
            if not hdc_window:
                raise WindowAccessDeniedError("Unable to acquire device context for active window.")

            mem_dc = gdi32.CreateCompatibleDC(hdc_window)
            if not mem_dc:
                raise DesktopCaptureError("Failed to create compatible memory DC.")

            hbitmap = gdi32.CreateCompatibleBitmap(hdc_window, width, height)
            if not hbitmap:
                raise DesktopCaptureError("Failed to allocate compatible bitmap.")

            old_obj = gdi32.SelectObject(mem_dc, hbitmap)

            if is_cancelled and is_cancelled():
                raise CaptureCancelledError("Desktop capture cancelled before raster transfer.")

            if user32.GetForegroundWindow() != hwnd:
                raise WindowFocusChangedError("Foreground window focus changed during capture.")

            ok = user32.PrintWindow(hwnd, mem_dc, self.PW_CLIENTONLY | self.PW_RENDERFULLCONTENT)
            if not ok:
                # Fallback to BitBlt from window client DC
                ok = gdi32.BitBlt(mem_dc, 0, 0, width, height, hdc_window, 0, 0, self.SRCCOPY)
            if not ok:
                raise WindowAccessDeniedError(
                    "Active window rejected raster capture (elevated UIPI or display-affinity protected)."
                )

            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth = width
            bmi.biHeight = height
            bmi.biPlanes = 1
            bmi.biBitCount = 24
            bmi.biCompression = 0  # BI_RGB

            pixel_size = row_stride * height
            raw_pixels = bytearray(pixel_size)
            c_buf = (ctypes.c_ubyte * pixel_size).from_buffer(raw_pixels)
            lines = gdi32.GetDIBits(
                mem_dc,
                hbitmap,
                0,
                height,
                c_buf,
                ctypes.byref(bmi),
                self.DIB_RGB_COLORS,
            )
            if lines != height:
                raise DesktopCaptureError("Failed to extract complete DIBits from captured bitmap.")

            if is_cancelled and is_cancelled():
                raise CaptureCancelledError("Desktop capture cancelled after raster transfer.")

            frame_buf = _build_bmp_24bit(width, height, raw_pixels)
            return CapturedFrame(
                image_bytes=frame_buf,
                width=width,
                height=height,
                image_format="bmp",
                capture_mode=capture_mode,
                window_title=window_title,
            )
        except Exception:
            if frame_buf is not None:
                zeroize_bytearray(frame_buf)
            raise
        finally:
            if raw_pixels is not None:
                zeroize_bytearray(raw_pixels)
            if mem_dc and old_obj:
                gdi32.SelectObject(mem_dc, old_obj)
            if hbitmap:
                gdi32.DeleteObject(hbitmap)
            if mem_dc:
                gdi32.DeleteDC(mem_dc)
            if hdc_window:
                user32.ReleaseDC(hwnd, hdc_window)
