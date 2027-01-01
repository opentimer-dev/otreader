"""The display program: polls OTReader's API, draws the screens and handles taps.

It runs as its own process, next to OTReader, so a display problem can never
disturb timing, and it uses only the public REST API, like the web page.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw

from display.client import Api, ApiError
from display.host import HostStatus
from display.screens import (
    HEIGHT, NAV_Y, SCREENS, WIDTH, draw_message, draw_offline, draw_status_bar, nav_buttons,
)
from display.system import SystemInfo, TimeSyncError
from display.ui import BAD, BG, GOOD, Button, Fonts

log = logging.getLogger(__name__)

FRAME_SECONDS = 0.25  # redraw at least this often (the clock, the race timer)
SLOW_POLL_SECONDS = 5.0  # capabilities and the web page address
MESSAGE_SECONDS = 4.0
HOST_POLL_SECONDS = 2.0  # network mode, Wi-Fi and clock sync
SYSTEM_POLL_SECONDS = 5.0  # the System screen's details, while it is shown
SYSTEM_PENDING_SECONDS = 1.0  # the same, until Wi-Fi and NTP are up
STARTUP_SECONDS = 60.0  # OTReader not answering is normal for this long after the display starts


@dataclass
class State:
    status: dict[str, Any] | None = None  # /reader/status (includes the race); None when OTReader is unreachable
    live: dict[str, Any] | None = None
    rate: dict[str, Any] | None = None
    system: dict[str, Any] | None = None
    caps: dict[str, Any] | None = None
    events: list[dict[str, Any]] | None = None
    error: str | None = None


class DisplayApp:
    def __init__(self, api: Api, output: Any, *, fonts: Fonts | None = None, rotate: int = 0,
                 refresh_seconds: float = 0.5, confirm_seconds: float = 3.0, web_port: int | None = None,
                 clock: Callable[[], float] = time.time,
                 host_reader: Callable[[], HostStatus] | None = None,
                 system_reader: Callable[[], SystemInfo] | None = None,
                 time_sync: Callable[[], Awaitable[None]] | None = None) -> None:
        self.api = api
        self.host_reader = host_reader
        self.host = HostStatus()
        self._last_host = -1e9
        self.system_reader = system_reader
        self.time_sync = time_sync
        self.system: SystemInfo | None = None  # None until the System screen is first shown
        self._last_system = -1e9
        self._reading_system = False
        self.output = output  # Framebuffer or PngOutput, or None until the framebuffer can be opened
        self.fonts = fonts or Fonts()
        self.rotate = rotate
        self.refresh_seconds = refresh_seconds
        self.confirm_seconds = confirm_seconds
        self.web_port = web_port
        self.now = clock
        self.state = State()
        self.screen = SCREENS[0]
        self.nav = nav_buttons()
        self.buttons: list[Button] = []  # the current screen's buttons, as last drawn
        self.armed: tuple[str, float] | None = None  # (button key, until)
        self.busy: set[str] = set()
        self.message: tuple[str, tuple[int, int, int], float] | None = None
        self.web_url: str | None = None
        self._dirty = asyncio.Event()
        self._poll_now = asyncio.Event()
        self._last_slow = -1e9
        self._tasks: set[asyncio.Task] = set()
        self._created = time.monotonic()
        self._reached = False  # OTReader has answered

    @property
    def booting(self) -> bool:
        """OTReader has not answered yet, but may just be starting."""
        return not self._reached and time.monotonic() - self._created < STARTUP_SECONDS

    # ------------------------------------------------------------ drawing

    def render(self) -> Image.Image:
        img = Image.new('RGB', (WIDTH, HEIGHT), BG)
        draw = ImageDraw.Draw(img)
        now = self.now()
        if self.armed and self.armed[1] < now:
            self.armed = None
        if self.state.status is None and self.screen.needs_otreader:
            self.buttons = []
            draw_offline(draw, self)
        else:
            self.buttons = self.screen.buttons(self)
            self.screen.draw(draw, self)
            for b in self.buttons:
                b.draw(draw, self.fonts, armed=self.armed is not None and self.armed[0] == b.key,
                       busy=b.key in self.busy)
        draw_status_bar(img, draw, self)
        for b in self.nav:
            b.style = 'selected' if b.meta['screen'] == self.screen.key else 'neutral'
            b.draw(draw, self.fonts)
        if self.message and self.message[2] > now:
            draw_message(draw, self, self.message[0], self.message[1])
        return img

    def show(self) -> None:
        if self.output is None:
            return
        img = self.render()
        if self.rotate == 180:
            img = img.rotate(180)
        if tuple(self.output.size) != (WIDTH, HEIGHT):
            img = img.resize(tuple(self.output.size))
        self.output.show(img)

    def redraw(self) -> None:
        self._dirty.set()

    # ------------------------------------------------------------ input

    def tap(self, x: int, y: int) -> None:
        log.debug('Tap at %d, %d', x, y)
        if y >= NAV_Y:
            for b in self.nav:
                if b.hit(x, y):
                    self.select(b.meta['screen'])
                    break
            self.redraw()
            return
        for b in self.buttons:
            if b.hit(x, y):
                self.press(b)
                break
        else:
            self.armed = None  # a tap elsewhere cancels a pending confirmation
        self.redraw()

    def select(self, key: str) -> None:
        self.screen = next(s for s in SCREENS if s.key == key)
        self.armed = None
        self._poll_now.set()

    def press(self, b: Button) -> None:
        if not b.enabled or b.key in self.busy or b.action is None or b.meta.get('current'):
            return
        now = self.now()
        if b.confirm and not (self.armed and self.armed[0] == b.key and self.armed[1] >= now):
            self.armed = (b.key, now + self.confirm_seconds)
            return
        self.armed = None
        self._spawn(self._run(b.key, b.action))

    async def _run(self, key: str, action: Callable[[], Awaitable[Any]]) -> None:
        self.busy.add(key)
        self.redraw()
        try:
            await action()
        except (ApiError, TimeSyncError) as exc:
            self.say(str(exc), BAD)
        except Exception as exc:
            log.exception('Display action %s failed', key)
            self.say(f'{type(exc).__name__}: {exc}', BAD)
        finally:
            self.busy.discard(key)
            self._poll_now.set()
            self.redraw()

    def say(self, message: str, color=GOOD) -> None:
        self.message = (message, color, self.now() + MESSAGE_SECONDS)
        self.redraw()

    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------ actions

    async def start_race(self) -> None:
        r = await self.api.post('/race/start?source=display')
        self.say('Race started' if r.get('changed') else 'The race had already started')

    async def reset_race(self) -> None:
        await self.api.post('/race/reset')
        self.say('Race start undone: waiting for the start')

    async def set_mode(self, mode: str) -> None:
        r = await self.api.put('/reader/mode', {'mode': mode})
        name = 'start line' if mode == 'start_line' else 'finish line'
        self.say(f'Profile: {name}' + ('' if r.get('applied_to_reader', True) else ' (applied when the reader connects)'))

    async def start_reading(self) -> None:
        await self.api.post('/reader/start')
        self.say('Reading started')

    async def stop_reading(self) -> None:
        await self.api.post('/reader/stop')
        self.say('Reading stopped')

    async def reconnect(self) -> None:
        await self.api.post('/reader/reconnect')
        self.say('Reconnected')

    async def connect(self) -> None:
        await self.api.post('/reader/connect')
        self.say('Connected')

    async def update_clock(self) -> None:
        try:
            await self.time_sync()
        finally:
            self._last_system = -1e9  # show the new update time at once
        self.say('Clock updated from NTP')

    # ------------------------------------------------------------ polling

    async def poll(self) -> None:
        """Fetch everything the screens show.  OTReader counts as offline when the status fails."""
        s = self.state
        self._poll_host()
        self._poll_system()
        try:
            s.status = await self.api.get('/reader/status')
            s.error = None
            self._reached = True
        except ApiError as exc:
            if s.status is not None:
                log.warning('OTReader not responding: %s', exc)
            s.status, s.error = None, str(exc)
            return

        async def get(path: str) -> Any:
            try:
                return await self.api.get(path)
            except ApiError:
                return None

        finish = s.status.get('mode') == 'finish_line'
        live, rate, system, events = await asyncio.gather(
            get('/live'), get('/live/rate'), get('/system/status'),
            get('/events?mode=finish_line&order_by=timestamp&order=desc&limit=6') if finish else asyncio.sleep(0, None))
        s.live, s.rate, s.system = live, rate, system
        s.events = (events or {}).get('events') if finish else None
        mono = time.monotonic()
        if mono - self._last_slow >= SLOW_POLL_SECONDS:
            self._last_slow = mono
            if s.status.get('connected'):
                s.caps = await get('/reader/capabilities') or s.caps
            self.web_url = self._web_url(s.status.get('host'))

    def _poll_host(self) -> None:
        """The Pi's own status: quick local reads, done even while OTReader is not responding."""
        mono = time.monotonic()
        if self.host_reader is None or mono - self._last_host < HOST_POLL_SECONDS:
            return
        self._last_host = mono
        try:
            self.host = self.host_reader()
        except Exception:
            log.exception('Reading the network and clock status failed')

    def _poll_system(self) -> None:
        """The System screen's details: read in the background, and only while that screen is shown."""
        mono = time.monotonic()
        if (self.system_reader is None or self.screen.key != 'system' or self._reading_system
                or mono - self._last_system < (SYSTEM_PENDING_SECONDS if self._system_pending() else SYSTEM_POLL_SECONDS)):
            return
        self._last_system = mono
        self._reading_system = True
        self._spawn(self._read_system())

    def _system_pending(self) -> bool:
        i = self.system
        return i is None or i.ntp_time is None or not (i.wifi and i.wifi.connected)

    async def _read_system(self) -> None:
        try:
            self.system = await asyncio.to_thread(self.system_reader)
        except Exception:
            log.exception('Reading the system details failed')
        finally:
            self._reading_system = False
            self.redraw()

    def _web_url(self, reader_host: str | None) -> str | None:
        """The address of the web page as seen from the race network."""
        if self.web_port is None:
            return None
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((reader_host or '192.0.2.1', 9))  # no packet is sent; picks the outgoing interface
                ip = sock.getsockname()[0]
        except OSError:
            return None
        return None if ip.startswith('0.') else f'http://{ip}:{self.web_port}/'

    async def poll_loop(self) -> None:
        while True:
            await self.poll()
            self.redraw()
            self._poll_now.clear()
            try:
                await asyncio.wait_for(self._poll_now.wait(), self.refresh_seconds)
            except TimeoutError:
                pass

    async def render_loop(self) -> None:
        while True:
            try:
                self.show()
            except Exception:
                log.exception('Drawing the display failed')
            self._dirty.clear()
            try:
                await asyncio.wait_for(self._dirty.wait(), FRAME_SECONDS)
            except TimeoutError:
                pass

    async def run(self, extra: list[Awaitable[Any]] | None = None) -> None:
        await asyncio.gather(self.poll_loop(), self.render_loop(), *(extra or []))
