"""The display's screens.  Each one draws its part of the 800x480 frame and lists its buttons.

Layout: status bar at the top (0-48), content (48-400), navigation bar at the bottom (400-480).
"""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageDraw

from display import icons

from display.ui import (
    ACCENT, BAD, BAR, BG, CARD, CARD2, GOOD, LINE, MUTED, TEXT, TRACK_ON, WARN, Box, Button, Fonts, center_text,
    dot, fit_font, text, text_size,
)

if TYPE_CHECKING:
    from display.app import DisplayApp

WIDTH, HEIGHT = 800, 480
STATUS_H = 48
NAV_Y = 400
CONTENT: Box = (0, STATUS_H, WIDTH, NAV_Y)
METER_MIN, METER_MAX = -85.0, -25.0  # dBm, as on the web page
HOLD_MS = 1000  # a read counts as "now" for this long
NTP_RECENT_SECONDS = 3600  # chrony asks its servers at least every 17 minutes, so an hour allows lost replies


# ------------------------------------------------------------------ data helpers


def parse_time(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        return None


def local_hms(iso: str | None, tenths: bool = False) -> str:
    dt = parse_time(iso)
    if dt is None:
        return '—'
    dt = dt.astimezone()
    s = dt.strftime('%H:%M:%S')
    return f'{s}.{dt.microsecond // 100000}' if tenths else s


def elapsed(iso: str | None, now: float | None = None) -> str:
    dt = parse_time(iso)
    if dt is None:
        return '—'
    secs = max(0, int((now if now is not None else time.time()) - dt.timestamp()))
    return f'{secs // 3600}:{secs // 60 % 60:02d}:{secs % 60:02d}'


def starting(st: dict[str, Any] | None) -> bool:
    """OTReader answers but is not ready: its mode, race and reader are not known yet."""
    return st is not None and st.get('startup', 'ready') != 'ready'


def reader_summary(st: dict[str, Any] | None, booting: bool = False) -> tuple[str, tuple[int, int, int]]:
    """A few words on the reader's state, and its colour."""
    if st is None:
        return ('OTReader starting…', WARN) if booting else ('OTReader offline', BAD)
    if starting(st):
        return ('Waiting for the clock', WARN) if st['startup'] == 'waiting_for_clock' else ('OTReader starting…', WARN)
    if st.get('test_mode_active'):
        return 'Antenna test', WARN
    if st.get('inventorying'):
        return 'Reading', GOOD
    if st.get('connected'):
        return 'Connected, not reading', WARN
    state = st.get('connection_state')
    if st.get('address_problem') or state == 'waiting_for_address':
        return 'No reader address', BAD
    if state in ('connecting', 'configuring'):
        return 'Connecting…', WARN
    if state == 'reconnect_wait':
        return 'Reader lost, retrying', BAD
    return 'Reader not connected', BAD


def last_full_second(series: list[int] | None) -> int | None:
    """The last complete second of a /live/rate series (the final entry is still filling)."""
    return series[-2] if series and len(series) >= 2 else None


def antenna_list(caps: dict[str, Any] | None, live: dict[str, Any] | None) -> list[tuple[int, bool | None]]:
    """(antenna, connected) for every antenna the reader has or that was read; connected may be unknown."""
    caps = caps or {}
    ants: dict[int, bool | None] = {a['antenna_id']: a.get('connected') for a in caps.get('antennas') or []}
    for i in range(1, (caps.get('max_antennas') or 0) + 1):
        ants.setdefault(i, None)
    for a in (live or {}).get('per_antenna') or []:
        if a.get('antenna') is not None:
            ants.setdefault(a['antenna'], None)
    result = sorted(ants.items())
    if len(result) > 8:  # big multiplexed readers: only the ones in use
        per = {a.get('antenna') for a in (live or {}).get('per_antenna') or []}
        result = [(i, c) for i, c in result if c or i in per][:8]
    return result


def rate_axis(peak: int) -> tuple[int, int]:
    """(step, top): the smallest 1/2/5 step covering the tallest bar in at most 5 steps (as on the web page)."""
    step, p = 1, 1
    while step * 5 < peak:
        step = next((s for s in (p, 2 * p, 5 * p) if s * 5 >= peak), 10 * p)
        p *= 10
    return step, max(step * math.ceil(peak / step), 5 if step == 1 else 0)


def tile(draw: ImageDraw.ImageDraw, fonts: Fonts, box: Box, label: str, value: str, color=TEXT) -> None:
    draw.rounded_rectangle(box, radius=10, fill=CARD, outline=LINE, width=1)
    x0, y0, x1, y1 = box
    text(draw, ((x0 + x1) / 2, y0 + 12), label, fonts.get(18), MUTED, 'ma')
    font = fit_font(draw, fonts, value, 48, x1 - x0 - 16, bold=True)
    text(draw, ((x0 + x1) / 2, (y0 + 34 + y1) / 2), value, font, color, 'mm')


def banner(draw: ImageDraw.ImageDraw, fonts: Fonts, box: Box, message: str, color) -> None:
    draw.rounded_rectangle(box, radius=8, fill=tuple(round(c * .25 + BG[i] * .75) for i, c in enumerate(color)),
                           outline=color, width=2)
    center_text(draw, box, message, fit_font(draw, fonts, message, 24, box[2] - box[0] - 24, bold=True), color)


def fmt_count(v: int | None) -> str:
    return '—' if v is None else f'{v:,}'


def fmt_short(v: int) -> str:
    '''999, 1.2K, 12K, 999K, 1.0M, 15M: short enough for a small tile.'''
    if v < 1000:
        return str(v)
    for div, unit in ((1_000, 'K'), (1_000_000, 'M')):
        x = v / div
        s = f'{x:.1f}' if x < 9.95 else f'{x:.0f}'
        if unit == 'M' or float(s) < 1000:
            return s + unit


def fmt_age(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return 'just now'
    for size, unit in ((86400, 'd'), (3600, 'h'), (60, 'min')):
        if s >= size:
            return f'{s // size} {unit} ago'


def ntp_summary(ntp_time: float | None, synced: bool | None, now: float) -> tuple[str, tuple[int, int, int]]:
    """Whether NTP updated the clock recently, and its colour."""
    if ntp_time is not None:
        age = now - ntp_time
        return f'NTP update {fmt_age(age)}', GOOD if age <= NTP_RECENT_SECONDS else WARN
    if synced:  # the kernel says so, but not when (no chrony)
        return 'Synchronised by NTP', GOOD
    return ('NTP status unknown', MUTED) if synced is None else ('Waiting for NTP…', WARN)


def antenna_count(caps: dict[str, Any] | None) -> str:
    connected, total = (caps or {}).get('connected_antennas'), (caps or {}).get('max_antennas')
    if connected is None:
        return 'Antennas: unknown'
    n = len(connected)
    if total:
        return f'{n} of {total} antennas connected'
    return f'{n} antenna{"" if n == 1 else "s"} connected'


# ------------------------------------------------------------------ screens


class Screen:
    key = ''
    nav_label = ''
    needs_otreader = True  # replaced by the offline message while OTReader is down

    def buttons(self, app: DisplayApp) -> list[Button]:
        return []

    def draw(self, draw: ImageDraw.ImageDraw, app: DisplayApp) -> None:
        raise NotImplementedError


class RaceScreen(Screen):
    """Start line: the big START RACE button, then the race clock.  Finish line: the latest finishes."""

    key, nav_label = 'race', 'Race'

    def buttons(self, app: DisplayApp) -> list[Button]:
        st = app.state.status
        if st is None or starting(st) or st.get('mode') != 'start_line':
            return []
        if not (st.get('race') or {}).get('started'):
            return [Button('race-start', (40, 112, 760, 248), 'START RACE', app.start_race, style='primary',
                           confirm='Tap again to start the race', font_size=60)]
        return [Button('race-reset', (612, 268, 760, 388), 'Undo start', app.reset_race, style='danger',
                       confirm='Tap again to undo', font_size=24, sublabel='back to waiting')]

    def draw(self, draw: ImageDraw.ImageDraw, app: DisplayApp) -> None:
        st = app.state.status or {}
        if starting(st):
            message, color = reader_summary(st)
            center_text(draw, CONTENT, message, app.fonts.get(36, True), color)
            return
        if st.get('mode') == 'finish_line':
            self._finish(draw, app)
            return
        f = app.fonts
        race = st.get('race') or {}
        rate, system = app.state.rate or {}, app.state.system or {}
        tags_seen = ((system.get('timing') or {}).get('inventory') or {}).get('tags')
        tiles = [('Tags seen', fmt_count(tags_seen)), ('Tags / s', fmt_count(last_full_second(rate.get('tags')))),
                 ('Reads / s', fmt_count(last_full_second(rate.get('reads'))))]
        if not race.get('started'):
            if st.get('inventorying') or st.get('test_mode_active'):
                center_text(draw, (0, 56, WIDTH, 104), 'Waiting for the start', f.get(28), MUTED)
            else:
                banner(draw, f, (40, 60, 760, 102), 'The reader is not reading: see Reader', WARN)
            x0, width = 40, 720
        else:
            source = {'gpio': 'start button', 'display': 'touchscreen', 'api': 'web page or API'}.get(race.get('source'), race.get('source') or '')
            when = f'Started at {local_hms(race.get("started_at"))}' + (f' by {source}' if source else '')
            center_text(draw, (0, 56, WIDTH, 96), when, f.get(26), MUTED)
            clock = elapsed(race.get('started_at'), app.now())
            center_text(draw, (0, 100, WIDTH, 256), clock, fit_font(draw, f, clock, 140, WIDTH - 60, bold=True), TEXT)
            if race.get('recovered'):
                text(draw, (WIDTH / 2, 248), 'resumed after a restart', f.get(16), WARN, 'ms')
            x0, width = 40, 556
        gap = 16
        w = (width - gap * (len(tiles) - 1)) // len(tiles)
        for i, (label, value) in enumerate(tiles):
            tile(draw, f, (x0 + i * (w + gap), 268, x0 + i * (w + gap) + w, 388), label, value)

    def _finish(self, draw: ImageDraw.ImageDraw, app: DisplayApp) -> None:
        f = app.fonts
        rate = app.state.rate or {}
        text(draw, (32, 62), 'Latest finishes', f.get(26, True), TEXT)
        per_s = last_full_second(rate.get('tags'))
        text(draw, (WIDTH - 32, 66), f'{fmt_count(per_s)} tags/s', f.get(20), MUTED, 'ra')
        events = app.state.events or []
        if not events:
            center_text(draw, (0, 120, WIDTH, 360), 'No finishes yet', f.get(30), MUTED)
            return
        mono = f.get(30, True)
        for i, ev in enumerate(events[:6]):
            y = 104 + i * 48
            draw.rounded_rectangle((24, y, WIDTH - 24, y + 42), radius=8, fill=CARD if i else CARD2)
            text(draw, (40, y + 21), local_hms(ev.get('timestamp'), tenths=True), mono, TEXT, 'lm')
            epc = ev.get('epc') or ''
            text(draw, (300, y + 21), epc[-8:] if len(epc) > 8 else epc, f.get(26), ACCENT, 'lm')
            ant = ev.get('antenna')
            text(draw, (WIDTH - 40, y + 21), f'antenna {ant}' if ant is not None else '', f.get(20), MUTED, 'rm')


class AntennaScreen(Screen):
    """Per-antenna signal and the tags-per-second histogram."""

    key, nav_label = 'antennas', 'Antennas'

    def draw(self, draw: ImageDraw.ImageDraw, app: DisplayApp) -> None:
        f = app.fonts
        live = app.state.live or {}
        ants = antenna_list(app.state.caps, live)
        per = {a.get('antenna'): a for a in live.get('per_antenna') or []}
        if not ants:
            center_text(draw, (0, 56, WIDTH, 226), 'No antenna information yet', f.get(26), MUTED)
        rows = 1 if len(ants) <= 4 else 2
        cols = max(1, min(4, math.ceil(len(ants) / rows))) if ants else 1
        gap, x0, y0, total_w, total_h = 12, 20, 58, WIDTH - 40, 168
        w = (total_w - gap * (cols - 1)) // cols
        h = (total_h - gap * (rows - 1)) // rows
        for n, (ant, connected) in enumerate(ants):
            r, c = divmod(n, cols)
            box = (x0 + c * (w + gap), y0 + r * (h + gap), x0 + c * (w + gap) + w, y0 + r * (h + gap) + h)
            self._antenna(draw, f, box, ant, connected, per.get(ant) or {}, compact=rows > 1)
        self._histogram(draw, f, (20, 238, WIDTH - 20, 392), app.state.rate)

    @staticmethod
    def _antenna(draw, f: Fonts, box: Box, ant: int, connected: bool | None, s: dict, compact: bool) -> None:
        x0, y0, x1, y1 = box
        draw.rounded_rectangle(box, radius=10, fill=CARD, outline=LINE, width=1)
        age = s.get('last_read_age_ms')
        now = s.get('last_rssi') if s.get('last_rssi') is not None and age is not None and age <= HOLD_MS else None
        if connected is False:
            state, color = 'Disconnected', BAD
        elif now is not None:
            state, color = 'Reading', GOOD
        elif connected:
            state, color = 'Connected', MUTED
        else:
            state, color = 'Unknown', MUTED
        text(draw, (x0 + 14, y0 + 12), f'Antenna {ant}', f.get(20, True), TEXT)
        dot(draw, (x1 - 20, y0 + 23), 8, BAD if connected is False else GOOD if connected else MUTED)
        value = '—' if now is None else f'{now:.0f}'
        if compact:
            text(draw, (x0 + 14, y1 - 12), value + ('' if now is None else ' dBm'), f.get(22, True), TEXT, 'ls')
            return
        text(draw, (x0 + 14, y0 + 40), state, f.get(18), color)
        vf = f.get(40, True)
        text(draw, (x0 + 14, y0 + 104), value, vf, TEXT, 'ls')
        if now is not None:
            text(draw, (x0 + 18 + text_size(draw, value, vf)[0], y0 + 104), 'dBm', f.get(18), MUTED, 'ls')
        # Signal meter, as on the web page: the bar is the latest read, the tick the peak.
        mx0, my0, mx1, my1 = x0 + 14, y0 + 116, x1 - 14, y0 + 128
        draw.rounded_rectangle((mx0, my0, mx1, my1), radius=4, fill=TRACK_ON if connected else LINE)
        pct = lambda v: max(0.0, min(1.0, (v - METER_MIN) / (METER_MAX - METER_MIN)))  # noqa: E731
        if now is not None:
            draw.rounded_rectangle((mx0, my0, mx0 + max(8, int((mx1 - mx0) * pct(now))), my1), radius=4, fill=GOOD)
        if s.get('peak_rssi') is not None:
            px = mx0 + int((mx1 - mx0) * pct(s['peak_rssi']))
            draw.line((px, my0 - 3, px, my1 + 3), fill=TEXT, width=2)
        counts = f'{fmt_short(s.get("unique_tags", 0))} tags · {fmt_short(s.get("reads", 0))} reads'
        text(draw, (x0 + 14, y1 - 10), counts, fit_font(draw, f, counts, 16, x1 - x0 - 28), MUTED, 'ls')

    @staticmethod
    def _histogram(draw, f: Fonts, box: Box, rate: dict | None) -> None:
        x0, y0, x1, y1 = box
        draw.rounded_rectangle(box, radius=10, fill=CARD, outline=LINE, width=1)
        text(draw, (x0 + 14, y0 + 10), 'Tags read per second', f.get(18, True), TEXT)
        series = (rate or {}).get('tags') or []
        if not series:
            center_text(draw, box, 'No data', f.get(20), MUTED)
            return
        latest = last_full_second(series)
        text(draw, (x1 - 14, y0 + 10), f'now {fmt_count(latest)}', f.get(18), MUTED, 'ra')
        step, top = rate_axis(max(series))
        px0, py0, px1, py1 = x0 + 44, y0 + 40, x1 - 14, y1 - 26
        small = f.get(14)
        for v in range(0, top + 1, step):
            y = py1 - (py1 - py0) * v / top
            draw.line((px0, y, px1, y), fill=LINE, width=1)
            text(draw, (px0 - 6, y), str(v), small, MUTED, 'rm')
        n = len(series)
        bw = (px1 - px0) / n
        for i, v in enumerate(series):
            if v <= 0:
                continue
            bx = px0 + i * bw
            by = py1 - (py1 - py0) * v / top
            draw.rectangle((bx + 1, by, bx + max(1, bw - 1), py1), fill=BAR)
        text(draw, (px0, py1 + 6), f'{n // 60} min ago' if n >= 120 else f'{n} s ago', small, MUTED, 'la')
        text(draw, (px1, py1 + 6), 'now', small, MUTED, 'ra')


class ReaderScreen(Screen):
    """Reader details, the web page address, and the reader controls."""

    key, nav_label = 'reader', 'Reader'

    def buttons(self, app: DisplayApp) -> list[Button]:
        st = app.state.status
        if st is None or starting(st):
            return []
        reading, connected, testing = st.get('inventorying'), st.get('connected'), st.get('test_mode_active')
        mode = st.get('mode')
        ask = 'Tap again' if reading else None
        buttons = [
            Button('mode-start', (488, 92, 630, 156), 'Start', lambda: app.set_mode('start_line'),
                   style='selected' if mode == 'start_line' else 'neutral', confirm=ask if mode != 'start_line' else None,
                   font_size=26, meta={'current': mode == 'start_line'}),
            Button('mode-finish', (636, 92, 778, 156), 'Finish', lambda: app.set_mode('finish_line'),
                   style='selected' if mode == 'finish_line' else 'neutral',
                   confirm=ask if mode != 'finish_line' else None, font_size=26, meta={'current': mode == 'finish_line'}),
        ]
        if reading:
            buttons.append(Button('reading', (488, 176, 778, 252), 'Stop reading', app.stop_reading, style='danger',
                                  confirm='Tap again to stop'))
        else:
            buttons.append(Button('reading', (488, 176, 778, 252), 'Start reading', app.start_reading,
                                  style='primary', enabled=bool(connected) and not testing))
        if connected:
            buttons.append(Button('connection', (488, 272, 778, 348), 'Reconnect', app.reconnect,
                                  confirm='Tap again to reconnect' if reading else None))
        else:
            buttons.append(Button('connection', (488, 272, 778, 348), 'Connect now', app.connect,
                                  enabled=st.get('connection_state') != 'waiting_for_address'))
        return buttons

    def draw(self, draw: ImageDraw.ImageDraw, app: DisplayApp) -> None:
        f = app.fonts
        st = app.state.status or {}
        summary, color = reader_summary(app.state.status)
        model = ' '.join(x for x in (st.get('manufacturer'), st.get('model')) if x) or '—'
        host = st.get('host')
        rows = [
            ('Reader', model, TEXT),
            ('Serial', st.get('serial_number') or '—', TEXT),
            ('State', summary, color),
            ('Address', f'{host}:{st.get("port")}' if host else (st.get('address_problem') or '—'), TEXT),
            ('Web page', app.web_url or 'no network address', ACCENT if app.web_url else MUTED),
        ]
        if st.get('last_error') and not st.get('connected'):
            rows.append(('Last error', st['last_error'], WARN))
        label_font = f.get(18)
        for i, (label, value, ink) in enumerate(rows):
            y = 64 + i * 54
            text(draw, (24, y), label, label_font, MUTED)
            text(draw, (24, y + 22), value, fit_font(draw, f, value, 24, 440, bold=label in ('State', 'Web page')), ink)
        if not starting(st):
            text(draw, (488, 64), 'Profile', label_font, MUTED)


class SystemScreen(Screen):
    """Cards for the Pi itself, its clock and Wi-Fi, and the reader connection."""

    key, nav_label = 'system', 'System'
    needs_otreader = False  # only the Reader card depends on it

    SYSTEM: Box = (16, 58, 394, 219)
    TIME: Box = (406, 58, 784, 219)
    WIFI: Box = (16, 231, 394, 392)
    READER: Box = (406, 231, 784, 392)

    @staticmethod
    def _button_box(card: Box) -> Box:
        return card[2] - 172, card[3] - 58, card[2] - 12, card[3] - 10

    def buttons(self, app: DisplayApp) -> list[Button]:
        st = app.state.status
        buttons = []
        if app.time_sync is not None:
            # The clock may jump, and race times with it: ask unless OTReader is known to be idle.
            idle = st is not None and not st.get('inventorying') and not (st.get('race') or {}).get('started')
            buttons.append(Button('time-sync', self._button_box(self.TIME),
                                  'Updating…' if 'time-sync' in app.busy else 'Update now', app.update_clock,
                                  confirm=None if idle else 'Tap again', font_size=22))
        if st is not None and st.get('connected'):
            buttons.append(Button('system-reconnect', self._button_box(self.READER), 'Reconnect', app.reconnect,
                                  confirm='Tap again' if st.get('inventorying') else None, font_size=22))
        return buttons

    def draw(self, draw: ImageDraw.ImageDraw, app: DisplayApp) -> None:
        f, info, st = app.fonts, app.system, app.state.status
        loading = 'Reading…' if info is None and app.system_reader is not None else None

        value = loading or (info and info.model) or 'Unknown system'
        cores = f'{info.cores} cores' if info and info.cores else 'Cores: unknown'
        memory = f'{info.memory_gb:g} GB memory' if info and info.memory_gb else 'Memory: unknown'
        self._card(draw, f, self.SYSTEM, 'System', value, TEXT, [] if loading else [(cores, None), (memory, None)])

        now = app.now()
        local = time.localtime(now)
        ntp = ntp_summary(info.ntp_time if info else None, app.host.clock_synced, now)
        if app.armed and app.armed[0] == 'time-sync':
            ntp = 'Race times may jump', WARN
        self._card(draw, f, self.TIME, 'Time', time.strftime('%H:%M:%S', local), TEXT, [ntp])
        text(draw, (self.TIME[2] - 16, self.TIME[1] + 12), time.strftime('%a %d %b %Y', local), f.get(18), MUTED, 'ra')

        if loading:
            value, color, lines = loading, TEXT, []
        elif info is None or info.wifi is None:
            value, color, lines = 'No Wi-Fi adapter', MUTED, []
        elif info.wifi.connected:
            signal = '' if info.wifi.dbm is None else f' · {info.wifi.dbm} dBm'
            value, color = info.ssid or 'Unknown network', TEXT
            lines = [('Connected', GOOD), (f'{info.wifi_interface}{signal}', None)]
        else:
            value, color = 'Not connected', WARN
            lines = [('Looking for a network…', WARN), (info.wifi_interface or '', None)]
        self._card(draw, f, self.WIFI, 'WiFi', value, color, lines)

        connected = bool(st and st.get('connected'))
        if connected:
            value, color, lines = 'Connected', GOOD, [(antenna_count(app.state.caps), None)]
        elif st is not None and not starting(st) and st.get('connection_state') == 'waiting_for_address':
            value, color, lines = 'Not connected', WARN, [('Waiting for the reader…', WARN)]
        else:
            summary, dot_color = reader_summary(st, app.booting)
            value, color, lines = 'Not connected', dot_color, [] if summary == 'Reader not connected' else [(summary, dot_color)]
        self._card(draw, f, self.READER, 'Reader', value, color, lines)

    @staticmethod
    def _card(draw: ImageDraw.ImageDraw, f: Fonts, box: Box, title: str, value: str, color,
              lines: list[tuple[str, tuple[int, int, int] | None]]) -> None:
        """A title, a large value and lines below it; a line with a colour gets a dot in it."""
        x0, y0, x1, _ = box
        draw.rounded_rectangle(box, radius=10, fill=CARD, outline=LINE, width=1)
        text(draw, (x0 + 16, y0 + 12), title, f.get(18), MUTED)
        text(draw, (x0 + 16, y0 + 54), value, fit_font(draw, f, value, 30, x1 - x0 - 32, bold=True), color, 'lm')
        for i, (line, dot_color) in enumerate(lines):
            x, y = x0 + 16, y0 + 84 + i * 30
            if dot_color is not None:
                dot(draw, (x + 7, y), 7, dot_color)
                x += 24
            text(draw, (x, y), line, fit_font(draw, f, line, 20, x1 - x - 16), TEXT, 'lm')


SCREENS: list[Screen] = [SystemScreen(), RaceScreen(), AntennaScreen(), ReaderScreen()]  # the first is shown at start-up


ICON = 28
ICON_GAP = 12


def draw_status_bar(img: Image.Image, draw: ImageDraw.ImageDraw, app: DisplayApp) -> None:
    """Left: the reader.  Right, towards the time: start or finish line, network mode, Wi-Fi (standalone
    only) and NTP clock sync."""
    f = app.fonts
    mid = STATUS_H // 2
    draw.rectangle((0, 0, WIDTH, STATUS_H - 1), fill=CARD)
    draw.line((0, STATUS_H - 1, WIDTH, STATUS_H - 1), fill=LINE)

    def icon(image: Image.Image, x: float) -> None:
        img.paste(image, (round(x), mid - image.height // 2), image)

    clock_font = f.get(24, True)
    x = WIDTH - 14
    text(draw, (x, mid), time.strftime('%H:%M:%S', time.localtime(app.now())), clock_font, TEXT, 'rm')
    x -= text_size(draw, '00:00:00', clock_font)[0] + 16
    host = app.host
    x -= ICON
    icon(icons.clock(host.clock_synced), x)
    if host.network_mode == 'standalone':
        x -= ICON + ICON_GAP
        icon(icons.wifi(host.wifi.bars if host.wifi else 0, bool(host.wifi and host.wifi.connected)), x)
    x -= ICON + ICON_GAP
    icon(icons.network(host.network_mode), x)

    st = app.state.status
    if st and not starting(st) and st.get('mode') in ('start_line', 'finish_line'):
        x -= 14
        draw.line((x, 12, x, STATUS_H - 12), fill=LINE, width=2)
        x -= 14
        start = st['mode'] == 'start_line'
        if start and (st.get('race') or {}).get('started'):
            label_font = f.get(16, True)
            text(draw, (x, mid), 'STARTED', label_font, GOOD, 'rm')
            x -= text_size(draw, 'STARTED', label_font)[0] + 10
        label_font = f.get(20, True)
        label = 'START' if start else 'FINISH'
        text(draw, (x, mid), label, label_font, TEXT, 'rm')
        x -= text_size(draw, label, label_font)[0] + 8 + ICON
        icon(icons.flag('start' if start else 'finish'), x)

    summary, color = reader_summary(st, app.booting)
    dot(draw, (22, mid), 9, color)
    text(draw, (40, mid), summary, fit_font(draw, f, summary, 22, int(x - 56), bold=True), TEXT, 'lm')


def nav_buttons() -> list[Button]:
    w = WIDTH // len(SCREENS)
    return [Button(f'nav-{s.key}', (i * w + 4, NAV_Y + 6, (i + 1) * w - 4, HEIGHT - 6), s.nav_label, font_size=28,
                   meta={'screen': s.key}) for i, s in enumerate(SCREENS)]


def draw_offline(draw: ImageDraw.ImageDraw, app: DisplayApp) -> None:
    f = app.fonts
    if app.booting:
        center_text(draw, CONTENT, 'OTReader is starting…', f.get(36, True), WARN)
        return
    center_text(draw, (0, 110, WIDTH, 170), 'OTReader is not responding', f.get(36, True), BAD)
    center_text(draw, (0, 180, WIDTH, 220), app.api.base_url, f.get(22), MUTED)
    if app.state.error:
        center_text(draw, (0, 224, WIDTH, 260), app.state.error, fit_font(draw, f, app.state.error, 20, WIDTH - 60),
                    MUTED)
    center_text(draw, (0, 290, WIDTH, 330), 'Retrying…', f.get(22), TEXT)


def draw_message(draw: ImageDraw.ImageDraw, app: DisplayApp, message: str, color) -> None:
    banner(draw, app.fonts, (60, NAV_Y - 64, WIDTH - 60, NAV_Y - 12), message, color)

