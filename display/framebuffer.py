"""Linux framebuffer output (``/dev/fb0``), plus a PNG file output for development.

The geometry and pixel format come from the framebuffer itself (FBIOGET_VSCREENINFO
and FBIOGET_FSCREENINFO), so 16-bit (RGB565) and 32-bit, RGB and BGR order, and
rows padded beyond the visible width all work.  A frame is only written when it
differs from the previous one.
"""

from __future__ import annotations

import fcntl
import logging
import os
import struct
from dataclasses import dataclass

import numpy as np
from PIL import Image

log = logging.getLogger(__name__)

FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602


@dataclass(frozen=True)
class ScreenInfo:
    width: int
    height: int
    bpp: int
    line_length: int  # bytes per row, may exceed width * bpp / 8
    red: tuple[int, int]  # (bit offset, bit length)
    green: tuple[int, int]
    blue: tuple[int, int]
    alpha: tuple[int, int] = (0, 0)
    xoffset: int = 0
    yoffset: int = 0

    @property
    def bytes_per_pixel(self) -> int:
        return self.bpp // 8

    def describe(self) -> str:
        order = 'BGR' if self.red[0] > self.blue[0] else 'RGB'
        return f'{self.width}x{self.height}, {self.bpp} bit {order}, {self.line_length} bytes per row'


def read_screen_info(fd: int) -> ScreenInfo:
    var = struct.unpack('=40I', fcntl.ioctl(fd, FBIOGET_VSCREENINFO, bytes(160)))
    # struct fb_fix_screeninfo: id[16], smem_start (unsigned long), smem_len, type, type_aux,
    # visual, xpanstep, ypanstep, ywrapstep (u16), line_length, ...  Native alignment.
    fmt = '@16sL4I3HI'
    fix = struct.unpack_from(fmt, fcntl.ioctl(fd, FBIOGET_FSCREENINFO, bytes(128)))
    return ScreenInfo(
        width=var[0], height=var[1], xoffset=var[4], yoffset=var[5], bpp=var[6],
        red=(var[8], var[9]), green=(var[11], var[12]), blue=(var[14], var[15]), alpha=(var[17], var[18]),
        line_length=fix[9],
    )


def pack_pixels(img: Image.Image, info: ScreenInfo) -> bytes:
    """The image as framebuffer bytes: each pixel packed at the screen's colour offsets."""
    if info.bpp not in (16, 32):
        raise ValueError(f'unsupported framebuffer depth: {info.bpp} bit')
    rgb = np.asarray(img.convert('RGB'), dtype=np.uint32)
    value = np.zeros(rgb.shape[:2], dtype=np.uint32)
    for channel, (offset, length) in enumerate((info.red, info.green, info.blue)):
        value |= (rgb[..., channel] >> (8 - length)) << offset
    if info.alpha[1]:
        value |= ((1 << info.alpha[1]) - 1) << info.alpha[0]
    pixels = value.astype('<u2' if info.bpp == 16 else '<u4')
    row_bytes = info.width * info.bytes_per_pixel
    if info.line_length == row_bytes:
        return pixels.tobytes()
    out = np.zeros((info.height, info.line_length), dtype=np.uint8)
    out[:, :row_bytes] = pixels.view(np.uint8).reshape(info.height, row_bytes)
    return out.tobytes()


class Framebuffer:
    """Writes frames to a framebuffer device (or, in tests, any file with a given geometry)."""

    def __init__(self, path: str, info: ScreenInfo | None = None) -> None:
        self.path = path
        self._fd = os.open(path, os.O_RDWR)
        try:
            self.info = info or read_screen_info(self._fd)
        except OSError:
            os.close(self._fd)
            raise
        self._offset = self.info.yoffset * self.info.line_length + self.info.xoffset * self.info.bytes_per_pixel
        self._last: bytes | None = None
        log.info('Framebuffer %s: %s', path, self.info.describe())

    @property
    def size(self) -> tuple[int, int]:
        return self.info.width, self.info.height

    def show(self, img: Image.Image) -> bool:
        """Write the frame if it changed.  Returns whether it was written."""
        data = pack_pixels(img, self.info)
        if data == self._last:
            return False
        os.pwrite(self._fd, data, self._offset)
        self._last = data
        return True

    def close(self) -> None:
        os.close(self._fd)


class PngOutput:
    """Development output: saves each changed frame as a PNG file."""

    def __init__(self, path: str, size: tuple[int, int] = (800, 480)) -> None:
        self.path = path
        self.size = size
        self._last: bytes | None = None

    def show(self, img: Image.Image) -> bool:
        data = img.tobytes()
        if data == self._last:
            return False
        tmp = f'{self.path}.tmp.png'
        img.save(tmp)
        os.replace(tmp, self.path)
        self._last = data
        return True

    def close(self) -> None:
        pass
