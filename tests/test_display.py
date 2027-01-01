"""Touchscreen display: pixel packing, framebuffer writes, touch decoding, screens and actions.

No display hardware is needed: the framebuffer is a plain file, touch events are fed in
directly, and the API runs in-process against the LLRP simulator."""

from __future__ import annotations

import asyncio
import struct
from contextlib import asynccontextmanager

import httpx
import numpy as np
import pytest
from PIL import Image

from app.main import create_app
from app.services import Services
from conftest import make_config, wait_for
from display import icons
from display import screens as sc
from display.app import DisplayApp
from display.client import Api, ApiError
from display.framebuffer import Framebuffer, ScreenInfo, pack_pixels
from display.host import HostStatus, Wifi, host_reader, read_network_mode, read_wifi
from display.touch import (
    ABS_MT_POSITION_X, ABS_MT_POSITION_Y, ABS_MT_SLOT, ABS_MT_TRACKING_ID, ABS_X, ABS_Y, BTN_TOUCH, EV_ABS, EV_KEY,
    EV_SYN, SYN_REPORT, Axis, TapDecoder, find_touch_device,
)

RGB565 = ScreenInfo(width=4, height=2, bpp=16, line_length=8, red=(11, 5), green=(5, 6), blue=(0, 5))
BGRA = ScreenInfo(width=4, height=2, bpp=32, line_length=16, red=(16, 8), green=(8, 8), blue=(0, 8), alpha=(24, 8))


def solid(colors: list[tuple[int, int, int]], height: int = 2) -> Image.Image:
    img = Image.new('RGB', (len(colors), height))
    for x, c in enumerate(colors):
        for y in range(height):
            img.putpixel((x, y), c)
    return img


# ------------------------------------------------------------------ framebuffer


def test_rgb565_packing():
    data = pack_pixels(solid([(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)]), RGB565)
    assert list(np.frombuffer(data, '<u2')[:4]) == [0xF800, 0x07E0, 0x001F, 0xFFFF]


def test_32_bit_bgr_order_and_alpha():
    data = pack_pixels(solid([(255, 0, 0), (0, 255, 0), (0, 0, 255), (1, 2, 3)]), BGRA)
    assert data[:16] == bytes([0, 0, 255, 255, 0, 255, 0, 255, 255, 0, 0, 255, 3, 2, 1, 255])  # B, G, R, A


def test_32_bit_rgb_order():
    info = ScreenInfo(width=1, height=1, bpp=32, line_length=4, red=(0, 8), green=(8, 8), blue=(16, 8))
    assert pack_pixels(solid([(10, 20, 30)], 1), info) == bytes([10, 20, 30, 0])


def test_padded_rows():
    info = ScreenInfo(width=2, height=2, bpp=16, line_length=8, red=(11, 5), green=(5, 6), blue=(0, 5))
    data = pack_pixels(solid([(255, 255, 255), (255, 255, 255)]), info)
    assert data == (b'\xff\xff\xff\xff' + b'\0' * 4) * 2


def test_unsupported_depth():
    with pytest.raises(ValueError):
        pack_pixels(solid([(0, 0, 0)]), ScreenInfo(1, 1, 24, 3, (16, 8), (8, 8), (0, 8)))


def test_framebuffer_writes_only_changes(tmp_path):
    path = tmp_path / 'fb'
    path.write_bytes(bytes(16))
    fb = Framebuffer(str(path), RGB565)
    try:
        red = solid([(255, 0, 0)] * 4)
        assert fb.show(red)
        assert path.read_bytes() == b'\x00\xf8' * 8
        assert not fb.show(red)
        assert fb.show(solid([(0, 0, 255)] * 4))
        assert path.read_bytes() == b'\x1f\x00' * 8
    finally:
        fb.close()


# ------------------------------------------------------------------ touch


def feed(decoder: TapDecoder, events: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    return [t for t in (decoder.feed(*e) for e in events) if t]


def mt_tap(x: int, y: int, tracking: int = 1) -> list[tuple[int, int, int]]:
    return [(EV_ABS, ABS_MT_TRACKING_ID, tracking), (EV_ABS, ABS_MT_POSITION_X, x), (EV_ABS, ABS_MT_POSITION_Y, y),
            (EV_KEY, BTN_TOUCH, 1), (EV_ABS, ABS_X, x), (EV_ABS, ABS_Y, y), (EV_SYN, SYN_REPORT, 0)]


MT_UP = [(EV_ABS, ABS_MT_TRACKING_ID, -1), (EV_KEY, BTN_TOUCH, 0), (EV_SYN, SYN_REPORT, 0)]


def test_multitouch_tap_once_per_touch():
    d = TapDecoder((800, 480), Axis(0, 799), Axis(0, 479))
    moves = [(EV_ABS, ABS_MT_POSITION_X, 130), (EV_SYN, SYN_REPORT, 0)]  # finger slides: not another tap
    assert feed(d, mt_tap(120, 300) + moves + MT_UP) == [(120, 300)]
    assert feed(d, mt_tap(700, 50, tracking=2) + MT_UP) == [(700, 50)]


def test_second_finger_is_ignored():
    d = TapDecoder((800, 480), Axis(0, 799), Axis(0, 479))
    second = [(EV_ABS, ABS_MT_SLOT, 1), (EV_ABS, ABS_MT_TRACKING_ID, 5), (EV_ABS, ABS_MT_POSITION_X, 600),
              (EV_SYN, SYN_REPORT, 0), (EV_ABS, ABS_MT_SLOT, 0)]
    assert feed(d, mt_tap(100, 100) + second) == [(100, 100)]


def test_single_touch_panel_is_scaled():
    d = TapDecoder((800, 480), Axis(0, 4095), Axis(0, 4095))
    events = [(EV_ABS, ABS_X, 4095), (EV_ABS, ABS_Y, 2048), (EV_KEY, BTN_TOUCH, 1), (EV_SYN, SYN_REPORT, 0)]
    assert feed(d, events) == [(799, 240)]


def test_rotated_180():
    d = TapDecoder((800, 480), Axis(0, 799), Axis(0, 479), rotate=180)
    assert feed(d, mt_tap(0, 0)) == [(799, 479)]


DEVICES = '''I: Bus=0003 Vendor=046d Product=c52b Version=0111
N: Name="Logitech USB Receiver"
H: Handlers=sysrq kbd event0 leds
B: EV=120013
B: KEY=1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe

I: Bus=0003 Vendor=046d Product=c52b Version=0111
N: Name="Logitech USB Receiver Mouse"
H: Handlers=mouse0 event1
B: EV=17
B: KEY=ffff0000 0 0 0 0
B: REL=1943

I: Bus=0000 Vendor=0000 Product=0000 Version=0000
N: Name="raspberrypi-ts"
H: Handlers=mouse1 event2
B: EV=b
B: KEY=400 0 0 0 0 0
B: ABS=260800000000003
'''


def test_find_touch_device():
    assert find_touch_device(DEVICES) == '/dev/input/event2'
    assert find_touch_device(DEVICES.split('\n\nI: Bus=0000')[0]) is None


# ------------------------------------------------------------------ helpers


def test_rate_axis():
    assert sc.rate_axis(0) == (1, 5)
    assert sc.rate_axis(3) == (1, 5)
    assert sc.rate_axis(7) == (2, 8)
    assert sc.rate_axis(48) == (10, 50)
    assert sc.rate_axis(130) == (50, 150)


def test_elapsed():
    assert sc.elapsed('2026-01-01T10:00:00Z', now=1767261600 + 3725) == '1:02:05'
    assert sc.elapsed(None) == '—'


def test_fmt_short():
    assert [sc.fmt_short(v) for v in (0, 999, 1000, 1234, 9949, 9950, 12_345, 999_499, 999_500,
                                      1_000_000, 1_250_000, 15_000_000, 1_234_567_890)] == [
        '0', '999', '1.0K', '1.2K', '9.9K', '10K', '12K', '999K', '1.0M',
        '1.0M', '1.2M', '15M', '1235M']


def test_reader_summary():
    assert sc.reader_summary(None)[0] == 'OTReader offline'
    assert sc.reader_summary({'inventorying': True, 'connected': True})[0] == 'Reading'
    assert sc.reader_summary({'connected': True})[0] == 'Connected, not reading'
    assert sc.reader_summary({'connection_state': 'reconnect_wait'})[0] == 'Reader lost, retrying'
    assert sc.reader_summary({'test_mode_active': True, 'inventorying': True})[0] == 'Antenna test'


def test_antenna_list():
    caps = {'max_antennas': 4, 'antennas': [{'antenna_id': 1, 'connected': True}, {'antenna_id': 3, 'connected': False}]}
    assert sc.antenna_list(caps, None) == [(1, True), (2, None), (3, False), (4, None)]
    assert sc.antenna_list(None, {'per_antenna': [{'antenna': 2}]}) == [(2, None)]


# ------------------------------------------------------------------ screens and taps (fake API)


START_STATUS = {'connection_state': 'inventorying', 'connected': True, 'inventorying': True, 'mode': 'start_line',
                'test_mode_active': False, 'manufacturer': 'Impinj', 'model': 'R420', 'serial_number': 'X1',
                'host': '10.0.0.5', 'port': 5084, 'race': {'started': False}}


class FakeServer:
    def __init__(self, status: dict) -> None:
        self.status = status
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix('/api/v1')
        if request.method != 'GET':
            self.calls.append(f'{request.method} {path}')
        if path == '/reader/status':
            return httpx.Response(200, json=self.status)
        if path == '/race/start':
            self.status['race'] = {'started': True, 'started_at': '2026-01-01T10:00:00Z', 'source': 'display'}
            return httpx.Response(200, json={'changed': True})
        if path == '/reader/mode' and request.method == 'PUT':
            return httpx.Response(409, json={'error': {'code': 'conflict', 'message': 'Mode change failed'}})
        if path == '/live/rate':
            return httpx.Response(200, json={'seconds': 120, 'tags': [0] * 100 + list(range(20)), 'reads': [0] * 120})
        return httpx.Response(200, json={})


@asynccontextmanager
async def fake_app(status: dict):
    server = FakeServer(status)
    api = Api('http://otreader', transport=httpx.MockTransport(server))
    app = DisplayApp(api, None, confirm_seconds=0.3)
    app.select('race')
    await app.poll()
    try:
        yield app, server
    finally:
        await api.close()


async def settle(app: DisplayApp) -> None:
    await asyncio.sleep(0.05)
    while app._tasks:
        await asyncio.gather(*app._tasks)
    await app.poll()


async def test_start_race_needs_two_taps():
    async with fake_app(dict(START_STATUS)) as (app, server):
        app.render()
        app.tap(400, 180)
        await settle(app)
        assert server.calls == [] and app.armed[0] == 'race-start'
        app.tap(400, 180)
        await settle(app)
        assert server.calls == ['POST /race/start']
        assert app.message[0] == 'Race started'
        app.render()
        assert [b.key for b in app.buttons] == ['race-reset']


async def test_confirmation_expires():
    async with fake_app(dict(START_STATUS)) as (app, server):
        app.render()
        app.tap(400, 180)
        await asyncio.sleep(0.4)
        app.render()
        assert app.armed is None
        app.tap(400, 180)
        await settle(app)
        assert server.calls == []


async def test_tap_elsewhere_cancels():
    async with fake_app(dict(START_STATUS)) as (app, server):
        app.render()
        app.tap(400, 180)
        app.tap(10, 300)
        app.tap(400, 180)
        await settle(app)
        assert server.calls == []


async def test_navigation_and_api_error_is_shown():
    async with fake_app(dict(START_STATUS)) as (app, server):
        app.render()
        app.tap(700, 440)
        assert app.screen.key == 'reader'
        app.render()
        app.tap(700, 124)  # Finish profile: armed because the reader is reading
        app.tap(700, 124)
        await settle(app)
        assert server.calls == ['PUT /reader/mode']
        assert app.message[0] == 'Mode change failed'


async def test_no_start_button_in_finish_mode():
    async with fake_app(dict(START_STATUS, mode='finish_line')) as (app, server):
        app.render()
        assert app.buttons == []
        app.tap(400, 180)
        await settle(app)
        assert server.calls == []


async def test_every_screen_draws():
    states = [dict(START_STATUS), dict(START_STATUS, inventorying=False),
              dict(START_STATUS, race={'started': True, 'started_at': '2026-01-01T10:00:00Z', 'source': 'gpio',
                                       'recovered': True}),
              dict(START_STATUS, mode='finish_line'),
              {'connection_state': 'reconnect_wait', 'connected': False, 'mode': 'start_line', 'race': {},
               'last_error': 'timed out', 'host': '10.0.0.5', 'port': 5084}]
    for status in states:
        async with fake_app(status) as (app, _):
            app.state.caps = {'max_antennas': 8, 'antennas': [{'antenna_id': i, 'connected': i < 3} for i in range(1, 9)]}
            app.state.events = [{'timestamp': '2026-01-01T10:00:01.25Z', 'epc': 'E2801160600002', 'antenna': 1}]
            for screen in sc.SCREENS:
                app.select(screen.key)
                img = app.render()
                assert img.size == (800, 480)


async def test_offline():
    api = Api('http://127.0.0.1:1', timeout=0.5)
    app = DisplayApp(api, None)
    app.select('race')
    try:
        await app.poll()
        assert app.state.status is None and 'not reachable' in app.state.error
        app.render()
        assert app.buttons == []
    finally:
        await api.close()


# ------------------------------------------------------------------ status bar: the Pi itself


def test_network_mode_file(tmp_path):
    path = tmp_path / 'network-mode'
    assert read_network_mode(str(path)) is None  # not written yet
    for content, want in (('standalone\n', 'standalone'), ('  NETWORK ', 'network'), ('', None), ('other', None)):
        path.write_text(content)
        assert read_network_mode(str(path)) == want
    assert read_network_mode(None) is None


def test_network_mode_directory(tmp_path):
    assert read_network_mode(str(tmp_path)) is None
    (tmp_path / 'networked').touch()
    assert read_network_mode(str(tmp_path)) == 'network'
    (tmp_path / 'networked').unlink()
    (tmp_path / 'standalone').touch()
    assert read_network_mode(str(tmp_path)) == 'standalone'


def test_wifi(tmp_path):
    sys_net, proc = tmp_path / 'net', tmp_path / 'wireless'
    assert read_wifi('wlan0', str(sys_net), str(proc)) is None  # no such interface
    (sys_net / 'wlan0').mkdir(parents=True)
    (sys_net / 'wlan0' / 'operstate').write_text('down\n')
    assert read_wifi('wlan0', str(sys_net), str(proc)) == Wifi(False)
    (sys_net / 'wlan0' / 'operstate').write_text('up\n')
    assert read_wifi('wlan0', str(sys_net), str(proc)) == Wifi(True, None)  # level unknown
    proc.write_text('Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n'
                    ' face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n'
                    'wlan0: 0000   44.  -66.  -256        0      0      0      0     17        0\n')
    assert read_wifi('wlan0', str(sys_net), str(proc)) == Wifi(True, -66)


def test_wifi_bars():
    assert [Wifi(True, dbm).bars for dbm in (-45, -60, -61, -70, -71, -90, None)] == [3, 3, 2, 2, 1, 1, 3]
    assert Wifi(False).bars == 0


def test_host_reader(tmp_path):
    (tmp_path / 'mode').write_text('standalone')
    read = host_reader(str(tmp_path / 'mode'), 'no-such-interface0', clock_synced=lambda: True)
    assert read() == HostStatus('standalone', None, True)


def test_icons_show_each_state():
    """Every state draws a different icon, so they can be told apart."""
    groups = [
        [icons.flag('start'), icons.flag('finish')],
        [icons.network('standalone'), icons.network('network'), icons.network(None)],
        [icons.wifi(b, True) for b in (1, 2, 3)] + [icons.wifi(0, False)],
        [icons.clock(True), icons.clock(False), icons.clock(None)],
    ]
    for group in groups:
        data = [im.tobytes() for im in group]
        assert len(set(data)) == len(data)
        assert all(im.size == (28, 28) and im.mode == 'RGBA' for im in group)


def status_bar_pixels(app: DisplayApp) -> bytes:
    return app.render().crop((300, 0, 680, 48)).tobytes()


async def test_status_bar_shows_the_host():
    async with fake_app(dict(START_STATUS)) as (app, _):
        frames = set()
        for host in (HostStatus(), HostStatus('network', None, True), HostStatus('standalone', Wifi(True, -50), True),
                     HostStatus('standalone', Wifi(False), True), HostStatus('standalone', Wifi(True, -50), False)):
            app.host = host
            frames.add(status_bar_pixels(app))
        assert len(frames) == 5
        app.host = HostStatus('network', Wifi(False), True)  # Wi-Fi is shown only in standalone mode
        network_without_wifi = status_bar_pixels(app)
        app.host = HostStatus('network', Wifi(True, -50), True)
        assert status_bar_pixels(app) == network_without_wifi


async def test_host_is_read_while_otreader_is_offline():
    api = Api('http://127.0.0.1:1', timeout=0.5)
    app = DisplayApp(api, None, host_reader=lambda: HostStatus('network', None, False))
    try:
        await app.poll()
        assert app.state.status is None and app.host == HostStatus('network', None, False)
        app.render()
    finally:
        await api.close()


async def test_rotation_and_output_size():
    class Out:
        size = (400, 240)
        frames = []

        def show(self, img):
            self.frames.append(img)

    async with fake_app(dict(START_STATUS)) as (app, _):
        app.output, app.rotate = Out(), 180
        app.show()
        assert Out.frames[0].size == (400, 240)


async def test_api_error_message():
    api = Api('http://x', transport=httpx.MockTransport(lambda r: httpx.Response(500, text='boom')))
    with pytest.raises(ApiError, match='HTTP 500'):
        await api.get('/reader/status')
    await api.close()


# ------------------------------------------------------------------ full stack


async def test_touch_starts_the_race_on_otreader(tmp_path, sim):
    config = make_config(tmp_path, port=sim.port, application={'mode': 'start_line'})
    svc = Services(config)
    await svc.start()
    api = Api('http://test', transport=httpx.ASGITransport(app=create_app(config, svc)))
    app = DisplayApp(api, None)
    app.select('race')
    try:
        await wait_for(lambda: svc.reader.connected, timeout=10)
        await app.poll()
        app.render()
        assert app.buttons[0].key == 'race-start'
        app.tap(400, 180)
        app.tap(400, 180)
        await settle(app)
        status = svc.race_status()
        assert status['started'] and status['source'] == 'display'
        app.render()
        app.select('antennas')
        app.render()
        app.select('reader')
        app.render()
        assert {b.key for b in app.buttons} == {'mode-start', 'mode-finish', 'reading', 'connection'}
    finally:
        await api.close()
        await svc.stop()


def test_input_event_size():
    from display.touch import EVENT
    assert EVENT.size == struct.calcsize('@llHHi')
