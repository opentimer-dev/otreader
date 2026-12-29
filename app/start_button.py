"""Race start button, reported over D-Bus.

A separate program watches the button on the GPIO pin and sends a D-Bus signal
on the system bus for each press:

    path       /dev/opentimer/ButtonPress
    interface  dev.opentimer.ButtonPress
    member     Pressed, with one string argument: the local time of the press

That program owns the pin and debounces it.  OTReader only listens for the
signal (jeepney, a pure-Python D-Bus library) and starts the race when it
arrives.  The race start time is when OTReader receives the signal, normally a
few milliseconds after the press; the press time the signal carries is logged.

If the bus cannot be reached, or the connection drops, OTReader runs on and
tries again every ``RETRY_SECONDS``, logging each new problem once.  Receiving
broadcast signals needs no D-Bus policy changes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from app.config import StartButtonConfig

log = logging.getLogger(__name__)

RETRY_SECONDS = 10.0


def bus_name(bus: str) -> str:
    """jeepney's name for a configured bus: SYSTEM, SESSION or a D-Bus address."""
    return bus.upper() if bus in ('system', 'session') else bus


class StartButton:
    """Listens for the button's D-Bus signal and calls ``on_press(sent_at)`` on the event loop."""

    def __init__(self, config: StartButtonConfig, on_press: Callable[[str | None], Any]) -> None:
        self.config = config
        self._on_press = on_press
        self._task: asyncio.Task[None] | None = None
        self._conn: Any = None
        self.ready = False  # subscribed to the signal
        self.error: str | None = None

    @property
    def signal_name(self) -> str:
        return f'{self.config.interface}.{self.config.signal}'

    def start(self) -> None:
        if self.config.ignored_settings:
            log.warning('start_button: %s ignored; the button now arrives over D-Bus (remove from the config)',
                        ', '.join(self.config.ignored_settings))
        if not self.config.enabled:
            return
        try:
            import jeepney  # noqa: F401
        except ImportError:
            self.error = 'the jeepney package is not installed'
            log.warning('Start button not available: %s (pip install jeepney)', self.error)
            return
        self._task = asyncio.get_running_loop().create_task(self._run(), name='start-button')

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._close()
        self.ready = False

    async def _close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass

    async def _run(self) -> None:
        last_error = None
        while True:
            try:
                await self._listen()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error = f'{type(exc).__name__}: {exc}' if str(exc) else type(exc).__name__
                if isinstance(exc, EOFError):
                    self.error = 'the D-Bus connection closed'
                if self.error != last_error:  # log each new problem once, not every retry
                    log.error('Start button: cannot listen on the %s D-Bus: %s; retrying every %.0f s',
                              self.config.bus, self.error, RETRY_SECONDS)
                    last_error = self.error
            finally:
                self.ready = False
                await self._close()
            await asyncio.sleep(RETRY_SECONDS)

    async def _listen(self) -> None:
        from jeepney import MatchRule, message_bus
        from jeepney.io.asyncio import open_dbus_connection
        from jeepney.low_level import MessageType

        cfg = self.config
        rule = MatchRule(type='signal', path=cfg.path, interface=cfg.interface, member=cfg.signal)
        self._conn = conn = await asyncio.wait_for(open_dbus_connection(bus=bus_name(cfg.bus)), 10)
        await conn.send(message_bus.AddMatch(rule))
        while True:
            msg = await conn.receive()
            kind = msg.header.message_type
            if kind == MessageType.error:  # the reply to AddMatch, if the bus refused it
                raise RuntimeError(f'the bus refused the subscription: {msg.body}')
            if kind == MessageType.method_return and not self.ready:  # AddMatch accepted
                self.ready, self.error = True, None
                log.info('Start button: listening for %s on the %s D-Bus', self.signal_name, cfg.bus)
            elif rule.matches(msg):
                sent_at = msg.body[0] if msg.body and isinstance(msg.body[0], str) else None
                self._on_press(sent_at)
