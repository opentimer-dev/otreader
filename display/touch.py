"""Touchscreen taps from the Linux input subsystem (``/dev/input/event*``).

Events are read directly from the device, without the ``evdev`` package (it
has no ready-built Raspberry Pi packages and would need a compiler).  Both
multi-touch panels (the official Raspberry Pi 7" display) and single-touch
USB panels work; coordinates are scaled from the device's range to the screen.
A tap is reported once, when the finger goes down.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
BTN_TOUCH = 0x14A
ABS_X, ABS_Y = 0x00, 0x01
ABS_MT_SLOT, ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_TRACKING_ID = 0x2F, 0x35, 0x36, 0x39

EVENT = struct.Struct('@llHHi')  # struct input_event: timeval, type, code, value
ABSINFO = struct.Struct('6i')  # value, minimum, maximum, fuzz, flat, resolution
RETRY_SECONDS = 5.0
WORD_BITS = struct.calcsize('L') * 8  # bitmap words in /proc/bus/input/devices are unsigned long


def _eviocgabs(axis: int) -> int:
    return (2 << 30) | (ABSINFO.size << 16) | (ord('E') << 8) | (0x40 + axis)  # _IOR('E', 0x40 + axis, absinfo)


@dataclass(frozen=True)
class Axis:
    minimum: int
    maximum: int

    def scale(self, value: int, size: int) -> int:
        span = self.maximum - self.minimum
        if span <= 0:
            return max(0, min(size - 1, value))
        return max(0, min(size - 1, round((value - self.minimum) * (size - 1) / span)))


class TapDecoder:
    """Turns raw input events into taps in screen coordinates."""

    def __init__(self, size: tuple[int, int], x_axis: Axis, y_axis: Axis, rotate: int = 0) -> None:
        self.width, self.height = size
        self.x_axis, self.y_axis = x_axis, y_axis
        self.rotate = rotate
        self._x: int | None = None
        self._y: int | None = None
        self._slot = 0
        self._down = False
        self._pending = False

    def feed(self, type_: int, code: int, value: int) -> tuple[int, int] | None:
        if type_ == EV_ABS:
            if code == ABS_MT_SLOT:
                self._slot = value
            elif self._slot != 0:
                pass  # only the first finger counts
            elif code in (ABS_X, ABS_MT_POSITION_X):
                self._x = value
            elif code in (ABS_Y, ABS_MT_POSITION_Y):
                self._y = value
            elif code == ABS_MT_TRACKING_ID:
                self._touch(value >= 0)
        elif type_ == EV_KEY and code == BTN_TOUCH:
            self._touch(value != 0)
        elif type_ == EV_SYN and code == SYN_REPORT and self._pending and self._x is not None and self._y is not None:
            self._pending = False
            x, y = self.x_axis.scale(self._x, self.width), self.y_axis.scale(self._y, self.height)
            if self.rotate == 180:
                x, y = self.width - 1 - x, self.height - 1 - y
            return x, y
        return None

    def _touch(self, down: bool) -> None:
        if down and not self._down:
            self._pending = True
        elif not down:
            self._pending = False
        self._down = down


def _bits(hexwords: str, word_bits: int = WORD_BITS) -> int:
    """A /proc/bus/input/devices bitmap ('B: ABS=...'): hex words, most significant first."""
    value = 0
    for word in hexwords.split():
        value = (value << word_bits) | int(word, 16)
    return value


def find_touch_device(devices_text: str) -> str | None:
    """The event device of the first touchscreen in /proc/bus/input/devices text."""
    for block in devices_text.strip().split('\n\n'):
        handler = re.search(r'^H: Handlers=.*?\b(event\d+)\b', block, re.M)
        abs_bits = re.search(r'^B: ABS=(.+)$', block, re.M)
        if not handler or not abs_bits:
            continue
        abs_ = _bits(abs_bits.group(1))
        key = re.search(r'^B: KEY=(.+)$', block, re.M)
        keys = _bits(key.group(1)) if key else 0
        multitouch = abs_ >> ABS_MT_POSITION_X & 1 and abs_ >> ABS_MT_POSITION_Y & 1
        single = abs_ >> ABS_X & 1 and abs_ >> ABS_Y & 1 and keys >> BTN_TOUCH & 1
        if multitouch or single:
            return f'/dev/input/{handler.group(1)}'
    return None


def read_axis(fd: int, axis: int) -> Axis:
    info = ABSINFO.unpack(fcntl.ioctl(fd, _eviocgabs(axis), bytes(ABSINFO.size)))
    return Axis(info[1], info[2])


class TouchInput:
    """Reads taps from the touchscreen and calls ``on_tap(x, y)`` on the event loop.

    Keeps looking for the device (every RETRY_SECONDS) if there is none or it goes away."""

    def __init__(self, device: str, size: tuple[int, int], rotate: int, on_tap: Callable[[int, int], None]) -> None:
        self.device = device  # 'auto' or a path
        self.size = size
        self.rotate = rotate
        self.on_tap = on_tap
        self.path: str | None = None

    def _open(self) -> tuple[int, TapDecoder]:
        path = self.device
        if path == 'auto':
            with open('/proc/bus/input/devices') as f:
                path = find_touch_device(f.read())
            if path is None:
                raise OSError('no touchscreen found')
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            try:
                x, y = read_axis(fd, ABS_MT_POSITION_X), read_axis(fd, ABS_MT_POSITION_Y)
                if x.maximum <= x.minimum:
                    raise OSError
            except OSError:
                x, y = read_axis(fd, ABS_X), read_axis(fd, ABS_Y)
        except OSError:
            os.close(fd)
            raise
        self.path = path
        log.info('Touchscreen %s: x %d..%d, y %d..%d', path, x.minimum, x.maximum, y.minimum, y.maximum)
        return fd, TapDecoder(self.size, x, y, self.rotate)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        last_error = None
        while True:
            try:
                fd, decoder = self._open()
            except OSError as exc:
                if str(exc) != last_error:
                    log.warning('Touch input not available: %s; retrying every %.0f s', exc, RETRY_SECONDS)
                    last_error = str(exc)
                await asyncio.sleep(RETRY_SECONDS)
                continue
            last_error = None
            lost = loop.create_future()

            def readable() -> None:
                try:
                    data = os.read(fd, EVENT.size * 64)
                except BlockingIOError:
                    return
                except OSError as exc:
                    if not lost.done():
                        lost.set_result(exc)
                    return
                for _, _, type_, code, value in EVENT.iter_unpack(data[:len(data) - len(data) % EVENT.size]):
                    tap = decoder.feed(type_, code, value)
                    if tap:
                        self.on_tap(*tap)

            loop.add_reader(fd, readable)
            try:
                exc = await lost
                log.warning('Touchscreen %s lost: %s', self.path, exc)
            finally:
                loop.remove_reader(fd)
                os.close(fd)
            await asyncio.sleep(RETRY_SECONDS)
