"""The display's System screen: what it reads from the Pi, its cards, and its two buttons."""

from __future__ import annotations

import subprocess

import pytest

from display import screens as sc
from display import system, timesync
from display.app import DisplayApp
from display.client import Api
from display.host import HostStatus, Wifi
from display.system import (
    SystemInfo, TimeSyncError, force_time_sync, parse_tracking, read_memory_gb, read_model, read_ssid,
    read_wifi_network, wifi_interfaces,
)
from display.ui import GOOD, MUTED, WARN
from test_display import START_STATUS, fake_app, settle

NOW = 1_790_000_000.0
TRACKING = ('C0A80101,192.168.1.1,2,1789999900.123456789,0.000001,0.000002,0.000003,-1.5,0.001,0.02,'
            '0.001,0.002,64.3,Normal\n')
INFO = SystemInfo('Raspberry Pi 5 Model B', 4, 8, NOW - 100, 'wlan0', Wifi(True, -55), 'timing50')
IDLE = dict(START_STATUS, inventorying=False)


# ------------------------------------------------------------------ reading the Pi


def test_model(tmp_path):
    tree, cpuinfo = tmp_path / 'model', tmp_path / 'cpuinfo'
    assert read_model(str(tree), str(cpuinfo)) is None
    cpuinfo.write_text('processor\t: 0\nmodel name\t: x\n\nModel\t\t: Raspberry Pi 4 Model B Rev 1.5\n')
    assert read_model(str(tree), str(cpuinfo)) == 'Raspberry Pi 4 Model B'
    tree.write_bytes(b'Raspberry Pi 5 Model B Rev 1.0\0')
    assert read_model(str(tree), str(cpuinfo)) == 'Raspberry Pi 5 Model B'


@pytest.mark.parametrize('kb,installed,want', [
    (8_245_000, True, 8), (3_884_000, True, 4), (16_600_000, True, 16), (440_000, True, 0.5),
    (14_127_296, False, 13.5),
])
def test_memory(tmp_path, kb, installed, want):
    path = tmp_path / 'meminfo'
    path.write_text(f'MemTotal:       {kb} kB\nMemFree: 1 kB\n')
    assert read_memory_gb(installed, str(path)) == want


def test_tracking():
    assert parse_tracking(TRACKING) == pytest.approx(1789999900.123, abs=.001)
    assert parse_tracking('00000000,,0,0.000000000,0,0,0,0,0,0,1,1,0,Not synchronised') is None
    assert parse_tracking(TRACKING.replace('C0A80101', '7F7F0101')) is None  # its own clock
    assert parse_tracking('506 Cannot talk to daemon') is None


def test_wifi_interfaces(tmp_path):
    for name in ('eth0', 'wlan0', 'wlan1'):
        (tmp_path / name).mkdir()
        if name != 'eth0':
            (tmp_path / name / 'phy80211').mkdir()
    assert wifi_interfaces('wlan1', str(tmp_path)) == ['wlan1', 'wlan0']


def test_wifi_network():
    def read(states):
        return read_wifi_network('wlan0', states.get, lambda name: f'net-{name}', lambda _: ['wlan0', 'wlan1'])
    assert read({}) == (None, None, None)
    assert read({'wlan0': Wifi(False)}) == ('wlan0', Wifi(False), None)
    assert read({'wlan0': Wifi(False), 'wlan1': Wifi(True)}) == ('wlan1', Wifi(True), 'net-wlan1')


def test_ssid(monkeypatch):
    import ctypes
    import struct

    def ioctl(fd, op, request):
        name, address, size, _ = struct.unpack_from('16sPHH', request)
        assert op == 0x8B1B and name.rstrip(b'\0') == b'wlan0' and size >= 32
        ctypes.memmove(address, b'timing50', 8)
        struct.pack_into('16sPHH', request, 0, name, address, 8, 1)

    assert read_ssid('no-such-if0') is None
    monkeypatch.setattr(system.fcntl, 'ioctl', ioctl)
    assert read_ssid('wlan0') == 'timing50'


# ------------------------------------------------------------------ texts


def test_ntp_summary():
    assert sc.ntp_summary(NOW - 5, True, NOW) == ('NTP update just now', GOOD)
    assert sc.ntp_summary(NOW - 600, True, NOW) == ('NTP update 10 min ago', GOOD)
    assert sc.ntp_summary(NOW - 7300, True, NOW) == ('NTP update 2 h ago', WARN)
    assert sc.ntp_summary(None, True, NOW) == ('Synchronised by NTP', GOOD)
    assert sc.ntp_summary(None, False, NOW) == ('Waiting for NTP…', WARN)
    assert sc.ntp_summary(None, None, NOW) == ('NTP status unknown', MUTED)


def test_antenna_count():
    assert sc.antenna_count(None) == 'Antennas: unknown'
    assert sc.antenna_count({'connected_antennas': [1, 3], 'max_antennas': 4}) == '2 of 4 antennas connected'
    assert sc.antenna_count({'connected_antennas': [], 'max_antennas': 4}) == '0 of 4 antennas connected'
    assert sc.antenna_count({'connected_antennas': [1]}) == '1 antenna connected'


# ------------------------------------------------------------------ the screen


def center(button) -> tuple[int, int]:
    x0, y0, x1, y1 = button.box
    return (x0 + x1) // 2, (y0 + y1) // 2


def tap(app, key: str) -> None:
    app.render()
    app.tap(*center(next(b for b in app.buttons if b.key == key)))


async def test_cards_draw_in_every_state():
    async with fake_app(dict(IDLE)) as (app, _):
        app.select('system')
        app.time_sync = force_time_sync
        app.system_reader = SystemInfo  # so that None means not read yet
        app.now = lambda: NOW
        frames = set()
        infos = [None, SystemInfo(), INFO, SystemInfo(wifi_interface='wlan0', wifi=Wifi(False))]
        for app.system in infos:
            for app.state.status in (dict(IDLE), {'connected': False, 'connection_state': 'reconnect_wait'}, None):
                frames.add(app.render().tobytes())
        assert len(frames) == 12


async def test_details_are_read_only_while_shown():
    reads = []

    def read():
        reads.append(1)
        return INFO

    async with fake_app(dict(IDLE)) as (app, _):
        app.system_reader = read
        await app.poll()
        assert not reads
        app.render()
        app.tap(100, 440)
        assert app.screen.key == 'system'
        await app.poll()
        await settle(app)
        assert app.system == INFO and len(reads) == 1


async def test_shown_while_otreader_is_offline():
    async with fake_app(dict(IDLE)) as (app, _):
        app.time_sync = force_time_sync
        app.state.status = None
        app.select('system')
        app.render()
        assert [b.key for b in app.buttons] == ['time-sync']
        app.select('reader')
        app.render()
        assert app.buttons == []


async def test_reconnect_only_while_connected():
    async with fake_app(dict(IDLE)) as (app, server):
        app.select('system')
        tap(app, 'system-reconnect')
        await settle(app)
        assert server.calls == ['POST /reader/reconnect']
        app.state.status = dict(IDLE, connected=False)
        app.render()
        assert app.buttons == []


@pytest.mark.parametrize('status,taps', [
    (IDLE, 1), (START_STATUS, 2), (dict(IDLE, race={'started': True, 'started_at': '2026-01-01T10:00:00Z'}), 2),
])
async def test_update_clock_asks_first_unless_idle(status, taps):
    calls = []

    async def sync():
        calls.append(1)

    async with fake_app(dict(status)) as (app, _):
        app.time_sync = sync
        app.select('system')
        for n in range(taps):
            assert not calls
            tap(app, 'time-sync')
            await settle(app)
        assert calls and app.message[0] == 'Clock updated from NTP'


async def test_update_clock_failure_is_shown():
    async def sync():
        raise TimeSyncError('Clock not updated: no time server answered')

    async with fake_app(dict(IDLE)) as (app, _):
        app.time_sync = sync
        app.select('system')
        tap(app, 'time-sync')
        await settle(app)
        assert app.message[0] == 'Clock not updated: no time server answered'
        assert not app.busy


async def test_start_up():
    async with fake_app(dict(IDLE, connected=False, startup='waiting_for_clock')) as (app, _):
        assert sc.reader_summary(app.state.status) == ('Waiting for the clock', WARN)
        for screen in sc.SCREENS:  # the mode and race are not known yet: nothing to tap
            app.select(screen.key)
            app.render()
            assert app.buttons == []


async def test_system_is_first_and_otreader_may_still_be_starting(monkeypatch):
    api = Api('http://127.0.0.1:1', timeout=0.5)
    app = DisplayApp(api, None)
    try:
        assert app.screen.key == app.nav[0].meta['screen'] == 'system'
        await app.poll()
        assert app.booting and sc.reader_summary(None, app.booting) == ('OTReader starting…', WARN)
        monkeypatch.setattr('display.app.STARTUP_SECONDS', 0)
        assert not app.booting
        app.render()
    finally:
        await api.close()


# ------------------------------------------------------------------ forcing an update


@pytest.mark.parametrize('start,status,error', [
    ((0, '', ''), '0', None),
    ((1, '', 'Job for otreader-timesync.service failed because ...'), '3', 'no time server answered'),
    ((1, '', 'Job for otreader-timesync.service failed because ...'), '1', 'see the otreader-timesync log'),
    ((5, '', 'Failed to start otreader-timesync.service: Unit not found.'), '0', 'Unit not found'),
])
async def test_force_time_sync(monkeypatch, start, status, error):
    async def systemctl(*args):
        return start if args[0] == 'start' else (0, status, '')

    monkeypatch.setattr(system, '_systemctl', systemctl)
    if error is None:
        await force_time_sync()
    else:
        with pytest.raises(TimeSyncError, match=error):
            await force_time_sync()


@pytest.mark.parametrize('times,code,commands', [
    ([100.0, 100.0, 200.0], 0, ['burst', 'makestep']),
    ([None, None, 200.0], 0, ['burst', 'makestep']),
    ([100.0] * 50, system.NO_ANSWER, ['burst']),  # never steps the clock on an old measurement
])
def test_timesync(monkeypatch, times, code, commands):
    ran, readings = [], iter(times)
    monkeypatch.setattr(timesync, 'WAIT_SECONDS', 0.05)
    monkeypatch.setattr(timesync, 'CHECK_SECONDS', 0.01)
    monkeypatch.setattr(timesync, 'read_ntp_time', lambda: next(readings))
    monkeypatch.setattr(timesync, 'chronyc', lambda *args: ran.append(args[0]))
    assert timesync.main() == code
    assert ran == commands


def test_timesync_chrony_failure(monkeypatch):
    def fail(*args):
        raise subprocess.CalledProcessError(1, 'chronyc')

    monkeypatch.setattr(timesync, 'read_ntp_time', lambda: None)
    monkeypatch.setattr(timesync, 'chronyc', fail)
    assert timesync.main() == 1
