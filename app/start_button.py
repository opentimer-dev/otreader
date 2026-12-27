"""Race start button on a GPIO pin (Raspberry Pi).

The button connects the pin to ground, so the pin is requested as an input with
the internal pull-up resistor: high when released, low when pressed.

A press counts only after the pin has stayed low for ``debounce_ms``, and the
next press only after it has stayed high for as long.  Contact bounce and short
electrical spikes on a long cable are ignored.  The press is reported that long
after the button went down (50 ms by default).

The pin is read with libgpiod (Python package ``gpiod`` 2.x) through the kernel
GPIO character device, which works on every Raspberry Pi model including the
Pi 5 and needs no root, only access to ``/dev/gpiochip*`` (group ``gpio``).
Edge events are read in a thread and debounced on the event loop.  If the pin
cannot be opened, OTReader runs on without the button and tries again every
``RETRY_SECONDS``.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import threading
from collections.abc import Callable
from typing import Any

from app.config import StartButtonConfig

log = logging.getLogger(__name__)

RETRY_SECONDS = 10.0
WAIT_SECONDS = 0.5  # how often the reading thread checks whether to stop
CONSUMER = 'otreader-start-button'


class Debouncer:
    """Turns raw pin changes into presses.  Runs on the event loop.

    ``pressed`` is the debounced state; ``on_press`` is called when it changes
    from released to pressed."""

    def __init__(self, loop: asyncio.AbstractEventLoop, debounce_s: float, on_press: Callable[[], Any]) -> None:
        self._loop = loop
        self._debounce_s = debounce_s
        self._on_press = on_press
        self._raw = False
        self.pressed = False
        self._timer: asyncio.TimerHandle | None = None

    def reset(self, pressed: bool) -> None:
        """Set the state without a press, e.g. a button already held when the pin is opened."""
        self.cancel()
        self._raw = self.pressed = pressed

    def update(self, pressed: bool) -> None:
        self._raw = pressed
        self.cancel()
        if pressed != self.pressed:
            self._timer = self._loop.call_later(self._debounce_s, self._settle)

    def _settle(self) -> None:
        self._timer = None
        if self._raw == self.pressed:
            return
        self.pressed = self._raw
        if self.pressed:
            self._on_press()

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None


def find_line(gpiod: Any, pin: int, chip: str) -> tuple[str, int]:
    """The chip path and line offset of BCM GPIO ``pin``.

    With ``chip`` auto, every chip is searched for the line named GPIO<pin>: the
    Raspberry Pi names its header lines that way, and the header chip is not
    gpiochip0 on every model and kernel."""
    if chip != 'auto':
        return chip, pin
    for path in sorted(glob.glob('/dev/gpiochip*')):
        try:
            with gpiod.Chip(path) as c:
                return path, c.line_offset_from_id(f'GPIO{pin}')
        except (OSError, ValueError):
            continue
    raise OSError(f'no GPIO chip has a line named GPIO{pin}')


class StartButton:
    """Watches the pin in a thread and calls ``on_press`` on the event loop."""

    def __init__(self, config: StartButtonConfig, on_press: Callable[[], Any], gpiod: Any = None) -> None:
        self.config = config
        self._on_press = on_press
        self._gpiod = gpiod  # injected by tests; imported on start otherwise
        self._loop: asyncio.AbstractEventLoop | None = None
        self._debouncer: Debouncer | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.ready = False  # the pin is open and watched
        self.error: str | None = None

    def start(self) -> None:
        if not self.config.enabled:
            return
        if self._gpiod is None:
            try:
                import gpiod
            except ImportError:
                self.error = 'the gpiod package is not installed'
                log.warning('Start button on GPIO %d not available: %s (pip install gpiod)',
                            self.config.gpio, self.error)
                return
            self._gpiod = gpiod
        self._loop = asyncio.get_running_loop()
        self._debouncer = Debouncer(self._loop, self.config.debounce_ms / 1000, self._on_press)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name='start-button', daemon=True)
        self._thread.start()

    async def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            await asyncio.to_thread(self._thread.join, WAIT_SECONDS + 2)
            self._thread = None
        if self._debouncer is not None:
            self._debouncer.cancel()
        self.ready = False

    # ------------------------------------------------------------ reading thread

    def _post(self, fn: Callable[..., Any], *args: Any) -> None:
        try:
            self._loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:  # the loop has closed during shutdown
            self._stop.set()

    def _run(self) -> None:
        last_error = None
        while not self._stop.is_set():
            try:
                self._watch()
            except Exception as exc:
                self.ready = False
                self.error = f'{type(exc).__name__}: {exc}'
                if self.error != last_error:  # log each new problem once, not every retry
                    log.error('Start button on GPIO %d not available: %s; retrying every %.0f s',
                              self.config.gpio, self.error, RETRY_SECONDS)
                    last_error = self.error
            self._stop.wait(RETRY_SECONDS)

    def _watch(self) -> None:
        gpiod = self._gpiod
        line, falling = gpiod.line, gpiod.EdgeEvent.Type.FALLING_EDGE
        path, offset = find_line(gpiod, self.config.gpio, self.config.chip)
        settings = gpiod.LineSettings(direction=line.Direction.INPUT, bias=line.Bias.PULL_UP,
                                      edge_detection=line.Edge.BOTH)
        with gpiod.request_lines(path, consumer=CONSUMER, config={offset: settings}) as request:
            held = request.get_value(offset) == line.Value.INACTIVE
            self._post(self._debouncer.reset, held)
            self.ready, self.error = True, None
            log.info('Start button ready on GPIO %d (%s line %d, pull-up, debounce %d ms)%s', self.config.gpio,
                     path, offset, self.config.debounce_ms, '; the button is held down now' if held else '')
            while not self._stop.is_set():
                if request.wait_edge_events(WAIT_SECONDS):
                    for event in request.read_edge_events():
                        self._post(self._debouncer.update, event.event_type == falling)
