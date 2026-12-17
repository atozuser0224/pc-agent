"""Windows screen capture, scaling and change detection.

Mirrors aical's `PhoneAgentSession.captureScreen`: capture the screen, scale to a
max side of 768 px, encode JPEG quality 65, and keep a mapping from the captured
image to physical screen pixels (`SkydiveDisplay`).
"""

from __future__ import annotations

import base64
import hashlib
import io
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from . import win32
from .protocol import ScreenInfo


@dataclass
class Display:
    """Mapping for one capture session: image size + physical virtual-screen size."""

    width: int
    height: int
    screen_width: int
    screen_height: int
    origin_x: int = 0
    origin_y: int = 0

    def to_info(self, image_base64: str = "", mime_type: str = "image/jpeg") -> ScreenInfo:
        return ScreenInfo(
            width=self.width,
            height=self.height,
            screen_width=self.screen_width,
            screen_height=self.screen_height,
            image_base64=image_base64,
            mime_type=mime_type,
        )

    def screen_point(self, nx: float, ny: float) -> tuple[int, int]:
        """Map normalized 0..1000 coordinates to physical virtual-screen pixels."""
        px = int(round((max(0.0, min(1000.0, float(nx))) / 1000.0) * self.screen_width))
        py = int(round((max(0.0, min(1000.0, float(ny))) / 1000.0) * self.screen_height))
        px = max(0, min(self.screen_width - 1, px)) + self.origin_x
        py = max(0, min(self.screen_height - 1, py)) + self.origin_y
        return px, py


@dataclass
class CapturedScreen:
    display: Display
    jpeg: bytes


class ScreenBackend:
    """GDI screen capture with Pillow JPEG encoding."""

    def __init__(self, *, dpi_aware: bool = True):
        if dpi_aware:
            win32.enable_dpi_awareness()

    def virtual_rect(self) -> tuple[int, int, int, int]:
        return win32.virtual_screen_rect()

    def _grab_rgb(self) -> tuple[int, int, int, int, Image.Image]:
        vx, vy, vw, vh, bgra = win32.capture_screen_bgra()
        image = Image.frombuffer("RGBA", (vw, vh), bgra, "raw", "BGRA", 0, 1).convert("RGB")
        return vx, vy, vw, vh, image

    def capture_jpeg(self, max_side: int = 768, quality: int = 65) -> CapturedScreen:
        vx, vy, vw, vh, image = self._grab_rgb()
        w, h = image.size
        scale = min(1.0, float(max_side) / max(w, h))
        if scale < 1.0:
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            image = image.resize((new_w, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=quality)
        jpeg = buf.getvalue()
        display = Display(
            width=image.size[0],
            height=image.size[1],
            screen_width=vw,
            screen_height=vh,
            origin_x=vx,
            origin_y=vy,
        )
        return CapturedScreen(display=display, jpeg=jpeg)

    def capture_full_png(self, out_path: str | Path, *, max_side: int | None = None) -> Display:
        vx, vy, vw, vh, image = self._grab_rgb()
        w, h = image.size
        if max_side and max(w, h) > max_side:
            scale = float(max_side) / max(w, h)
            image = image.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path, format="PNG")
        return Display(
            width=image.size[0],
            height=image.size[1],
            screen_width=vw,
            screen_height=vh,
            origin_x=vx,
            origin_y=vy,
        )

    def capture_full_jpeg(self, out_path: str | Path, *, max_side: int = 768, quality: int = 80) -> Display:
        captured = self.capture_jpeg(max_side=max_side, quality=quality)
        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(captured.jpeg)
        return captured.display

    def fingerprint(self) -> str:
        """Fast low-resolution hash for detecting screen changes between actions."""
        _vx, _vy, _vw, _vh, image = self._grab_rgb()
        small = image.resize((64, 36), Image.Resampling.BILINEAR).convert("L")
        return hashlib.sha1(small.tobytes()).hexdigest()


def jpeg_to_base64(jpeg: bytes) -> str:
    return base64.b64encode(jpeg).decode("ascii")


def display_fallback() -> Display:
    vx, vy, vw, vh = win32.virtual_screen_rect()
    return Display(width=vw, height=vh, screen_width=vw, screen_height=vh, origin_x=vx, origin_y=vy)
