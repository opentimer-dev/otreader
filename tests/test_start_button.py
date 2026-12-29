"""Race start button reported over D-Bus: listening, reconnecting, and starting the race.

These tests run a private dbus-daemon and send the same signal as the button
program on the Raspberry Pi."""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from app import start_button as sb
from app.config import StartButtonConfig, load_config
from app.services import Services
from conftest import make_config, wait_for

pytestmark = pytest.mark.skipif(not shutil.which('dbus-daemon'), reason='needs dbus-daemon')

PATH, INTERFACE, SIGNAL = '/dev/opentimer/ButtonPress', 'dev.opentimer.ButtonPress', 'Pressed'


class Bus:
    """A private message bus, started and stopped by the test."""

    def __init__(self, directory: Path) -> None:
        self.socket = directory / 'bus'
        self.address = f'unix:path={self.socket}'
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        self.socket.unlink(missing_ok=True)
        self.proc = subprocess.Popen(['dbus-daemon', '--session', '--nofork', f'--address={self.address}'],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 5
        while not self.socket.exists():
            assert time.monotonic() < deadline, 'dbus-daemon did not start'
            time.sleep(0.01)

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(5)
            self.proc = None

    async def emit(self, sent_at: str = '2026-12-29T10:00:00.123456', path: str = PATH,
                   interface: str = INTERFACE, signal: str = SIGNAL) -> None:
        """Send the signal as the button program does (a fresh connection each time is fine)."""
        from jeepney import DBusAddress, new_signal
        from jeepney.io.asyncio import open_dbus_connection

        conn = await open_dbus_connection(bus=self.address)
        try:
            await conn.send(new_signal(DBusAddress(path, interface=interface), signal, 's', (sent_at,)))
        finally:
            await conn.close()


@pytest.fixture
def bus(tmp_path):
    b = Bus(tmp_path)
    b.start()
    yield b
    b.stop()


@pytest.fixture
def quick_retry(monkeypatch):
    monkeypatch.setattr(sb, 'RETRY_SECONDS', 0.1)


def config(bus: Bus, **kw) -> StartButtonConfig:
    return StartButtonConfig(**({'bus': bus.address} | kw))


async def listening(cfg: StartButtonConfig) -> tuple[sb.StartButton, list]:
    presses: list = []
    button = sb.StartButton(cfg, presses.append)
    button.start()
    await wait_for(lambda: button.ready)
    return button, presses


# ------------------------------------------------------------------ listening


def test_bus_names():
    assert sb.bus_name('system') == 'SYSTEM'
    assert sb.bus_name('session') == 'SESSION'
    assert sb.bus_name('unix:path=/run/x') == 'unix:path=/run/x'


async def test_signal_is_a_press(bus):
    button, presses = await listening(config(bus))
    try:
        await bus.emit('2026-12-29T10:00:00.5')
        await wait_for(lambda: presses)
        assert presses == ['2026-12-29T10:00:00.5']
    finally:
        await button.stop()


async def test_other_signals_are_ignored(bus):
    button, presses = await listening(config(bus))
    try:
        await bus.emit(signal='Released')
        await bus.emit(path='/somewhere/else')
        await bus.emit(interface='dev.opentimer.Other')
        await bus.emit('real')
        await wait_for(lambda: presses)
        await asyncio.sleep(0.05)
        assert presses == ['real']
    finally:
        await button.stop()


async def test_configured_names_are_used(bus):
    button, presses = await listening(config(bus, path='/x/Y', interface='x.Y', signal='Go'))
    try:
        await bus.emit()  # the default names
        await bus.emit('go', path='/x/Y', interface='x.Y', signal='Go')
        await wait_for(lambda: presses)
        assert presses == ['go']
    finally:
        await button.stop()


async def test_waits_for_the_bus_and_reconnects(tmp_path, quick_retry, caplog):
    bus = Bus(tmp_path)
    presses: list = []
    button = sb.StartButton(config(bus), presses.append)
    with caplog.at_level(logging.ERROR):
        button.start()
        await wait_for(lambda: button.error)
        await asyncio.sleep(0.35)  # several retries
    assert not button.ready
    assert caplog.text.count('cannot listen') == 1  # logged once, not on every retry
    try:
        bus.start()
        await wait_for(lambda: button.ready)
        await bus.emit('first')
        await wait_for(lambda: presses == ['first'])
        bus.stop()  # e.g. dbus restarted
        await wait_for(lambda: not button.ready)
        await wait_for(lambda: button.error and 'connection closed' in button.error)
        bus.start()
        await wait_for(lambda: button.ready)
        await bus.emit('second')
        await wait_for(lambda: presses == ['first', 'second'])
    finally:
        await button.stop()
        bus.stop()


async def test_disabled_does_not_listen(bus):
    button = sb.StartButton(config(bus, enabled=False), lambda sent_at: None)
    button.start()
    await asyncio.sleep(0.05)
    assert not button.ready and button._task is None
    await button.stop()


async def test_old_gpio_settings_are_ignored(tmp_path, caplog):
    path = tmp_path / 'c.yaml'
    path.write_text('reader: {host: 10.0.0.1}\nstart_button: {enabled: false, gpio: 27, chip: auto, debounce_ms: 50}\n')
    cfg = load_config(path).start_button
    assert cfg.ignored_settings == ['gpio', 'chip', 'debounce_ms']
    with caplog.at_level(logging.WARNING):
        sb.StartButton(cfg, lambda sent_at: None).start()
    assert 'gpio, chip, debounce_ms ignored' in caplog.text


# ------------------------------------------------------------------ race start


async def with_button(tmp_path, sim, bus, mode):
    cfg = make_config(tmp_path, port=sim.port, application={'mode': mode},
                      start_button={'enabled': True, 'bus': bus.address})
    svc = Services(cfg)
    await svc.start()
    await wait_for(lambda: svc.start_button.ready)
    return svc


async def test_press_starts_the_race_in_start_line_mode(tmp_path, sim, bus, caplog):
    svc = await with_button(tmp_path, sim, bus, 'start_line')
    try:
        assert not svc.race_status()['started']
        with caplog.at_level(logging.INFO):
            await bus.emit('2026-12-29T10:00:00.25')
            await wait_for(lambda: svc.race_status()['started'])
        status = svc.race_status()
        assert status['source'] == 'gpio' and status['started_at']
        assert 'Start button pressed (at 2026-12-29T10:00:00.25)' in caplog.text
        started_at = status['started_at']
        await bus.emit()  # a second press changes nothing
        await asyncio.sleep(0.1)
        assert svc.race_status()['started_at'] == started_at
    finally:
        await svc.stop()


async def test_press_is_ignored_in_finish_line_mode(tmp_path, sim, bus, caplog):
    svc = await with_button(tmp_path, sim, bus, 'finish_line')
    try:
        await bus.emit()
        await asyncio.sleep(0.1)
        assert not svc.race_status()['started']
        assert 'ignored' in caplog.text
    finally:
        await svc.stop()
