"""Operating mode switch on a GPIO pin, read at startup.

The GPIO library is replaced by a fake, so these tests run without a Raspberry Pi."""

from __future__ import annotations

import logging
import sys
from enum import Enum
from types import SimpleNamespace

import pytest

from app import mode_switch as ms
from app.config import ModeSwitchConfig, OperatingMode
from app.services import Services
from conftest import make_config

FINISH, START = OperatingMode.FINISH_LINE, OperatingMode.START_LINE


class Value(Enum):
    INACTIVE = 0
    ACTIVE = 1


class FakeGpiod:
    """Answers get_value from ``values`` in turn (True = high), then repeats the last."""

    def __init__(self, *values: bool, missing: bool = False) -> None:
        self.values = list(values)
        self.missing = missing
        self.requests: list[dict] = []
        self.line = SimpleNamespace(
            Value=Value,
            Direction=SimpleNamespace(INPUT='input'),
            Bias=SimpleNamespace(PULL_UP='pull-up'),
        )
        outer = self

        class Chip:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def line_offset_from_id(self, name):
                if outer.missing:
                    raise OSError('no such line')
                return {'GPIO23': 23}[name]

        class Request:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get_value(self, offset):
                high = outer.values.pop(0) if len(outer.values) > 1 else outer.values[0]
                return Value.ACTIVE if high else Value.INACTIVE

        self.Chip = Chip
        self._Request = Request

    def LineSettings(self, **kw):
        return kw

    def request_lines(self, path, consumer, config):
        self.requests.append({'path': path, 'consumer': consumer, 'config': config})
        return self._Request()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(ms.time, 'sleep', lambda s: None)


def cfg(**kw) -> ModeSwitchConfig:
    return ModeSwitchConfig(**({'chip': '/dev/gpiochip0'} | kw))


def test_low_is_start_line_high_is_finish_line():
    assert ms.read_mode_switch(cfg(), FakeGpiod(False)) == START
    assert ms.read_mode_switch(cfg(), FakeGpiod(True)) == FINISH


def test_input_with_pull_up():
    gpiod = FakeGpiod(True)
    ms.read_mode_switch(cfg(), gpiod)
    assert gpiod.requests == [{'path': '/dev/gpiochip0', 'consumer': 'otreader-mode-switch',
                               'config': {23: {'direction': 'input', 'bias': 'pull-up'}}}]


def test_a_spike_is_outvoted():
    assert ms.read_mode_switch(cfg(), FakeGpiod(True, False, False, False, False)) == START
    assert ms.read_mode_switch(cfg(), FakeGpiod(True, True, False, True, True)) == FINISH


def test_disabled_reads_nothing():
    gpiod = FakeGpiod(False)
    assert ms.read_mode_switch(cfg(enabled=False), gpiod) is None
    assert gpiod.requests == []


def test_unreadable_pin_gives_none(monkeypatch, caplog):
    monkeypatch.setattr(ms, 'find_line', lambda *a: (_ for _ in ()).throw(OSError('no GPIO chip has GPIO23')))
    with caplog.at_level(logging.ERROR):
        assert ms.read_mode_switch(cfg(chip='auto'), FakeGpiod(False)) is None
    assert 'GPIO23' in caplog.text


def test_no_gpiod_package(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, 'gpiod', None)  # makes `import gpiod` raise ImportError
    with caplog.at_level(logging.WARNING):
        assert ms.read_mode_switch(cfg()) is None
    assert 'gpiod' in caplog.text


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

    monkeypatch.setattr(ms.glob, 'glob', lambda pattern: ['/dev/gpiochip4', '/dev/gpiochip0', '/dev/gpiochip10'])
    gpiod = SimpleNamespace(Chip=Chip)
    assert ms.find_line(gpiod, 27, 'auto') == ('/dev/gpiochip4', 27)
    assert ms.find_line(gpiod, 27, '/dev/gpiochip2') == ('/dev/gpiochip2', 27)
    with pytest.raises(OSError, match=r'no GPIO chip has a line named GPIO5 \(searched /dev/gpiochip0, '):
        ms.find_line(gpiod, 5, 'auto')


def test_find_line_reports_why_a_chip_cannot_be_searched(monkeypatch):
    def chip(path):
        raise PermissionError(13, 'Permission denied', path)

    monkeypatch.setattr(ms.glob, 'glob', lambda pattern: ['/dev/gpiochip0'])
    with pytest.raises(OSError, match='/dev/gpiochip0: Permission denied; the user needs .*group gpio'):
        ms.find_line(SimpleNamespace(Chip=chip), 27, 'auto')

    def blocked(path):  # systemd DeviceAllow refuses with EPERM
        raise PermissionError(1, 'Operation not permitted', path)

    with pytest.raises(OSError, match='Operation not permitted; the user needs'):
        ms.find_line(SimpleNamespace(Chip=blocked), 27, 'auto')
    monkeypatch.setattr(ms.glob, 'glob', lambda pattern: [])
    with pytest.raises(OSError, match='no /dev/gpiochip'):
        ms.find_line(SimpleNamespace(Chip=chip), 27, 'auto')


# --------------------------------------------------------------------------- at startup


async def start(tmp_path, switch: OperatingMode | None, **sections) -> Services:
    # Port 9 (discard): nothing answers, and OTReader never waits for the reader at startup.
    svc = Services(make_config(tmp_path, port=9, **sections))
    svc.mode_switch_reader = lambda config: switch
    await svc.start()
    return svc


async def test_switch_sets_the_mode(tmp_path):
    for switch, want in ((START, START), (FINISH, FINISH), (None, FINISH)):
        svc = await start(tmp_path, switch, application={'mode': 'finish_line'})
        try:
            assert svc.reader.mode == want
        finally:
            await svc.stop()


async def test_switch_wins_over_the_saved_mode(tmp_path):
    svc = await start(tmp_path, None)
    await svc.set_mode(START)  # remembered for the next start
    await svc.stop()
    svc = await start(tmp_path, FINISH)
    try:
        assert svc.reader.mode == FINISH
    finally:
        await svc.stop()


async def test_resumed_race_kept_if_the_switch_agrees(tmp_path):
    svc = await start(tmp_path, START)
    await svc.start_race('api')
    await svc.stop()
    svc = await start(tmp_path, START)
    try:
        assert svc.engine.race_started and svc.race_recovered
    finally:
        await svc.stop()


async def test_resumed_race_undone_if_the_switch_changes_the_mode(tmp_path, caplog):
    svc = await start(tmp_path, START)
    await svc.start_race('api')
    await svc.stop()
    with caplog.at_level(logging.WARNING):
        svc = await start(tmp_path, FINISH)
    try:
        assert svc.reader.mode == FINISH
        assert not svc.engine.race_started and not svc.race_recovered and svc.race_state.race is None
        assert 'undoing the start' in caplog.text
    finally:
        await svc.stop()
