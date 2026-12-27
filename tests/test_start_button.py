"""Race start button on a GPIO pin: debouncing, pin setup, and starting the race.

The GPIO library is replaced by a fake, so these tests run without a Raspberry Pi."""

from __future__ import annotations

import asyncio
import threading
from enum import Enum
from types import SimpleNamespace

import pytest

from app import start_button as sb
from app.config import StartButtonConfig
from app.services import Services
from conftest import make_config, wait_for

DEBOUNCE_S = 0.05


class Value(Enum):
    INACTIVE = 0
    ACTIVE = 1


class EventType(Enum):
    RISING_EDGE = 1
    FALLING_EDGE = 2


class FakePin:
    """The fake kernel side: one input line and its edge events."""

    def __init__(self, held: bool = False) -> None:
        self.low = held
        self.events: list[EventType] = []
        self.cond = threading.Condition()
        self.requests: list[dict] = []
        self.fail_requests = 0

    def set(self, low: bool) -> None:
        with self.cond:
            if low != self.low:
                self.low = low
                self.events.append(EventType.FALLING_EDGE if low else EventType.RISING_EDGE)
                self.cond.notify_all()


class FakeRequest:
    def __init__(self, pin: FakePin) -> None:
        self.pin = pin

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_value(self, offset):
        return Value.INACTIVE if self.pin.low else Value.ACTIVE

    def wait_edge_events(self, timeout):
        with self.pin.cond:
            return self.pin.cond.wait_for(lambda: self.pin.events, timeout)

    def read_edge_events(self):
        with self.pin.cond:
            events, self.pin.events = self.pin.events, []
        return [SimpleNamespace(event_type=e) for e in events]


def fake_gpiod(pin: FakePin) -> SimpleNamespace:
    def request_lines(path, config, consumer=None):
        if pin.fail_requests:
            pin.fail_requests -= 1
            raise PermissionError(13, 'Permission denied', path)
        pin.requests.append({'path': path, 'config': config, 'consumer': consumer})
        return FakeRequest(pin)

    line = SimpleNamespace(
        Value=Value,
        Direction=SimpleNamespace(INPUT='input'),
        Bias=SimpleNamespace(PULL_UP='pull-up'),
        Edge=SimpleNamespace(BOTH='both'),
    )
    return SimpleNamespace(line=line, EdgeEvent=SimpleNamespace(Type=EventType),
                           LineSettings=lambda **kw: kw, request_lines=request_lines)


def config(**kw) -> StartButtonConfig:
    return StartButtonConfig(**({'chip': '/dev/gpiochip0', 'debounce_ms': int(DEBOUNCE_S * 1000)} | kw))


async def settle():
    await asyncio.sleep(DEBOUNCE_S * 3)


# ------------------------------------------------------------------ debouncer


async def test_bounces_make_one_press():
    presses = []
    d = sb.Debouncer(asyncio.get_running_loop(), DEBOUNCE_S, lambda: presses.append(1))
    for level in (True, False, True, False, True):  # contact bounce, ending pressed
        d.update(level)
        await asyncio.sleep(0.005)
    assert presses == []  # not before the pin has been steady for the debounce time
    await settle()
    assert presses == [1] and d.pressed
    for level in (False, True, False):  # release bounce, ending released
        d.update(level)
        await asyncio.sleep(0.005)
    await settle()
    assert presses == [1] and not d.pressed


async def test_short_spike_is_ignored():
    presses = []
    d = sb.Debouncer(asyncio.get_running_loop(), DEBOUNCE_S, lambda: presses.append(1))
    d.update(True)
    await asyncio.sleep(DEBOUNCE_S / 3)
    d.update(False)
    await settle()
    assert presses == [] and not d.pressed


async def test_second_press_needs_a_release():
    presses = []
    d = sb.Debouncer(asyncio.get_running_loop(), DEBOUNCE_S, lambda: presses.append(1))
    d.update(True)
    await settle()
    d.update(False)
    await asyncio.sleep(DEBOUNCE_S / 3)  # too short to count as a release
    d.update(True)
    await settle()
    assert presses == [1]
    d.update(False)
    await settle()
    d.update(True)
    await settle()
    assert presses == [1, 1]


async def test_held_at_start_is_not_a_press():
    presses = []
    d = sb.Debouncer(asyncio.get_running_loop(), DEBOUNCE_S, lambda: presses.append(1))
    d.reset(True)
    await settle()
    assert presses == []
    d.update(False)
    await settle()
    d.update(True)
    await settle()
    assert presses == [1]


async def test_zero_debounce_still_presses_once():
    presses = []
    d = sb.Debouncer(asyncio.get_running_loop(), 0, lambda: presses.append(1))
    d.update(True)
    d.update(True)
    await asyncio.sleep(0.01)
    assert presses == [1]


# ------------------------------------------------------------------ pin


async def test_pin_is_an_input_with_pull_up_and_both_edges():
    pin, presses = FakePin(), []
    button = sb.StartButton(config(gpio=27), lambda: presses.append(1), gpiod=fake_gpiod(pin))
    button.start()
    try:
        await wait_for(lambda: button.ready)
        req = pin.requests[0]
        assert req['path'] == '/dev/gpiochip0' and req['consumer'] == sb.CONSUMER
        assert req['config'] == {27: {'direction': 'input', 'bias': 'pull-up', 'edge_detection': 'both'}}
        for low in (True, False, True, False, True):  # bouncing contact
            pin.set(low)
            await asyncio.sleep(0.003)
        await settle()
        assert presses == [1]
        pin.set(False)
        await settle()
        pin.set(True)
        await settle()
        assert presses == [1, 1]
    finally:
        await button.stop()
    assert not button.ready


async def test_button_held_when_opened_waits_for_release():
    pin, presses = FakePin(held=True), []
    button = sb.StartButton(config(), lambda: presses.append(1), gpiod=fake_gpiod(pin))
    button.start()
    try:
        await wait_for(lambda: button.ready)
        await settle()
        assert presses == []
        pin.set(False)
        await settle()
        pin.set(True)
        await settle()
        assert presses == [1]
    finally:
        await button.stop()


async def test_pin_error_is_retried(monkeypatch):
    monkeypatch.setattr(sb, 'RETRY_SECONDS', 0.05)
    pin = FakePin()
    pin.fail_requests = 2
    button = sb.StartButton(config(), lambda: None, gpiod=fake_gpiod(pin))
    button.start()
    try:
        await wait_for(lambda: button.error and 'Permission denied' in button.error)
        await wait_for(lambda: button.ready)
        assert button.error is None
    finally:
        await button.stop()


async def test_disabled_does_nothing():
    pin = FakePin()
    button = sb.StartButton(config(enabled=False), lambda: None, gpiod=fake_gpiod(pin))
    button.start()
    await asyncio.sleep(0.05)
    assert pin.requests == [] and not button.ready
    await button.stop()


def test_find_line_by_name(monkeypatch):
    class Chip:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def line_offset_from_id(self, name):
            if self.path == '/dev/gpiochip4' and name == 'GPIO27':
                return 27
            raise OSError(2, 'No such file or directory')

    monkeypatch.setattr(sb.glob, 'glob', lambda pattern: ['/dev/gpiochip4', '/dev/gpiochip0', '/dev/gpiochip10'])
    gpiod = SimpleNamespace(Chip=Chip)
    assert sb.find_line(gpiod, 27, 'auto') == ('/dev/gpiochip4', 27)
    assert sb.find_line(gpiod, 27, '/dev/gpiochip2') == ('/dev/gpiochip2', 27)
    with pytest.raises(OSError, match='GPIO5'):
        sb.find_line(gpiod, 5, 'auto')


# ------------------------------------------------------------------ race start


async def with_button(tmp_path, sim, mode):
    cfg = make_config(tmp_path, port=sim.port, application={'mode': mode},
                      start_button={'enabled': True, 'chip': '/dev/gpiochip0', 'debounce_ms': 50})
    pin = FakePin()
    svc = Services(cfg)
    svc.start_button._gpiod = fake_gpiod(pin)
    await svc.start()
    await wait_for(lambda: svc.start_button.ready)
    return svc, pin


async def press(pin):
    pin.set(True)
    await settle()
    pin.set(False)
    await settle()


async def test_press_starts_the_race_in_start_line_mode(tmp_path, sim):
    svc, pin = await with_button(tmp_path, sim, 'start_line')
    try:
        assert not svc.race_status()['started']
        await press(pin)
        await wait_for(lambda: svc.race_status()['started'])
        status = svc.race_status()
        assert status['source'] == 'gpio' and status['started_at']
        started_at = status['started_at']
        await press(pin)  # a second press changes nothing
        assert svc.race_status()['started_at'] == started_at
    finally:
        await svc.stop()


async def test_press_is_ignored_in_finish_line_mode(tmp_path, sim, caplog):
    svc, pin = await with_button(tmp_path, sim, 'finish_line')
    try:
        await press(pin)
        await asyncio.sleep(0.1)
        assert not svc.race_status()['started']
        assert 'ignored' in caplog.text
    finally:
        await svc.stop()
