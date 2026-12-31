"""Status bar icons, drawn with Pillow at four times their size and scaled down for smooth edges.

Each icon is an RGBA image, cached by its arguments, so a redraw costs only a paste."""

from __future__ import annotations

from functools import lru_cache

from PIL import Image, ImageDraw

from display.ui import BAD, BG, GOOD, LINE, MUTED, TEXT, WARN

SS = 4  # supersampling factor


def _canvas(size: int) -> tuple[Image.Image, ImageDraw.ImageDraw, float]:
    img = Image.new('RGBA', (size * SS, size * SS), (0, 0, 0, 0))
    return img, ImageDraw.Draw(img), size * SS / 100  # draw in a 100 x 100 box


def _done(img: Image.Image, size: int) -> Image.Image:
    return img.resize((size, size), Image.LANCZOS)


@lru_cache(maxsize=64)
def flag(kind: str, size: int = 28) -> Image.Image:
    """start: a green flag; finish: a checkered flag."""
    img, d, u = _canvas(size)
    d.rounded_rectangle((14 * u, 6 * u, 22 * u, 96 * u), radius=3 * u, fill=TEXT)  # pole
    x0, y0, x1, y1 = 22, 10, 92, 60
    if kind == 'start':
        d.polygon([(x0 * u, y0 * u), (x1 * u, y0 * u), (78 * u, 35 * u), (x1 * u, y1 * u), (x0 * u, y1 * u)],
                  fill=GOOD)
    else:
        cols, rows = 4, 3
        w, h = (x1 - x0) / cols, (y1 - y0) / rows
        for r in range(rows):
            for c in range(cols):
                fill = TEXT if (r + c) % 2 == 0 else BG
                d.rectangle(((x0 + c * w) * u, (y0 + r * h) * u, (x0 + (c + 1) * w) * u, (y0 + (r + 1) * h) * u),
                            fill=fill)
        d.rectangle((x0 * u, y0 * u, x1 * u, y1 * u), outline=TEXT, width=round(3 * u))
    return _done(img, size)


@lru_cache(maxsize=64)
def network(mode: str | None, size: int = 28) -> Image.Image:
    """network: three linked devices; standalone: one device on its own; unknown: one grey device and '?'."""
    img, d, u = _canvas(size)
    lw = round(7 * u)

    def node(cx, cy, r, color):
        d.rounded_rectangle(((cx - r) * u, (cy - r * 0.8) * u, (cx + r) * u, (cy + r * 0.8) * u), radius=4 * u,
                            fill=color)

    if mode == 'network':
        d.line((50 * u, 30 * u, 50 * u, 52 * u), fill=TEXT, width=lw)
        d.line((18 * u, 52 * u, 82 * u, 52 * u), fill=TEXT, width=lw)
        d.line((18 * u, 52 * u, 18 * u, 72 * u), fill=TEXT, width=lw)
        d.line((82 * u, 52 * u, 82 * u, 72 * u), fill=TEXT, width=lw)
        node(50, 22, 17, TEXT)
        node(18, 80, 15, TEXT)
        node(82, 80, 15, TEXT)
    elif mode == 'standalone':  # one computer, no links
        d.rounded_rectangle((8 * u, 12 * u, 92 * u, 72 * u), radius=7 * u, fill=TEXT)
        d.rounded_rectangle((18 * u, 22 * u, 82 * u, 62 * u), radius=3 * u, fill=BG)
        d.rectangle((42 * u, 72 * u, 58 * u, 84 * u), fill=TEXT)
        d.rounded_rectangle((26 * u, 82 * u, 74 * u, 92 * u), radius=3 * u, fill=TEXT)
    else:
        node(50, 50, 30, MUTED)
        d.line((38 * u, 50 * u, 62 * u, 50 * u), fill=BG, width=lw)
    return _done(img, size)


@lru_cache(maxsize=64)
def wifi(bars: int, connected: bool, size: int = 28) -> Image.Image:
    """Three arcs and a dot, lit up to ``bars``; struck through in red when not connected."""
    img, d, u = _canvas(size)
    cx, cy = 50, 86
    lw = round(10 * u)
    for i, r in enumerate((30, 54, 78), start=1):
        color = TEXT if connected and i <= bars else LINE
        d.arc(((cx - r) * u, (cy - r) * u, (cx + r) * u, (cy + r) * u), 225, 315, fill=color, width=lw)
    d.ellipse(((cx - 9) * u, (cy - 9) * u, (cx + 9) * u, (cy + 9) * u), fill=TEXT if connected else LINE)
    if not connected:
        d.line((14 * u, 14 * u, 86 * u, 90 * u), fill=BAD, width=round(9 * u))
    return _done(img, size)


@lru_cache(maxsize=64)
def clock(synced: bool | None, size: int = 28) -> Image.Image:
    """A clock face with a badge: a green tick when NTP has synced the clock, an amber '!' when not."""
    img, d, u = _canvas(size)
    face = TEXT if synced is not None else MUTED
    d.ellipse((4 * u, 4 * u, 82 * u, 82 * u), outline=face, width=round(9 * u))
    d.line((43 * u, 43 * u, 43 * u, 20 * u), fill=face, width=round(8 * u))
    d.line((43 * u, 43 * u, 60 * u, 53 * u), fill=face, width=round(8 * u))
    if synced is None:
        return _done(img, size)
    badge = GOOD if synced else WARN
    d.ellipse((50 * u, 50 * u, 97 * u, 97 * u), fill=badge, outline=BG, width=round(5 * u))
    if synced:
        d.line([(61 * u, 74 * u), (71 * u, 84 * u), (86 * u, 64 * u)], fill=BG, width=round(7 * u), joint='curve')
    else:
        d.line((73.5 * u, 60 * u, 73.5 * u, 77 * u), fill=BG, width=round(7 * u))
        d.ellipse((69.5 * u, 81 * u, 77.5 * u, 89 * u), fill=BG)
    return _done(img, size)
