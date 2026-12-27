"""Drawing helpers for the display: colours, fonts, text and buttons.

Colours follow the web page's dark theme, so the two look like one product.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from PIL import ImageDraw, ImageFont

BG = (14, 19, 24)
CARD = (22, 29, 36)
CARD2 = (28, 36, 45)
LINE = (42, 51, 61)
TEXT = (230, 237, 243)
MUTED = (139, 152, 165)
GOOD = (63, 185, 80)
WARN = (210, 153, 34)
BAD = (248, 81, 73)
ACCENT = (88, 166, 255)
BAR = (57, 135, 229)  # histogram bars; validated against CARD for the web page
TRACK_ON = (11, 74, 29)

BUTTON_STYLES = {
    # style: (fill, outline, text)
    'neutral': (CARD2, LINE, TEXT),
    'primary': ((31, 111, 58), (44, 138, 74), TEXT),
    'danger': ((107, 37, 34), (138, 48, 44), TEXT),
    'selected': ((31, 74, 122), ACCENT, TEXT),
    'armed': ((122, 86, 10), WARN, TEXT),
}

FONT_DIRS = ['/usr/share/fonts/truetype/dejavu', '/usr/share/fonts/dejavu', '/usr/share/fonts/TTF']
REGULAR, BOLD = 'DejaVuSans.ttf', 'DejaVuSans-Bold.ttf'

Box = tuple[int, int, int, int]


class Fonts:
    """TrueType fonts by size.  DejaVu Sans is used if installed (it is on Raspberry Pi OS);
    otherwise Pillow's built-in font."""

    def __init__(self, regular: str | None = None, bold: str | None = None) -> None:
        self.regular = regular or self._find(REGULAR)
        self.bold = bold or self._find(BOLD) or self.regular

    @staticmethod
    def _find(name: str) -> str | None:
        for d in FONT_DIRS:
            path = os.path.join(d, name)
            if os.path.exists(path):
                return path
        return None

    @lru_cache(maxsize=64)
    def get(self, size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        path = self.bold if bold else self.regular
        if path:
            return ImageFont.truetype(path, size)
        return ImageFont.load_default(size)


def text_size(draw: ImageDraw.ImageDraw, text: str, font: Any) -> tuple[int, int]:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return right - left, bottom - top


def fit_font(draw: ImageDraw.ImageDraw, fonts: Fonts, text: str, size: int, max_width: int, bold: bool = False,
             min_size: int = 12) -> Any:
    """The largest font up to ``size`` in which ``text`` fits ``max_width``."""
    while size > min_size and text_size(draw, text, fonts.get(size, bold))[0] > max_width:
        size -= 2
    return fonts.get(size, bold)


def text(draw: ImageDraw.ImageDraw, xy: tuple[float, float], s: str, font: Any, fill=TEXT, anchor: str = 'la') -> None:
    draw.text(xy, s, font=font, fill=fill, anchor=anchor)


def center_text(draw: ImageDraw.ImageDraw, box: Box, s: str, font: Any, fill=TEXT) -> None:
    x0, y0, x1, y1 = box
    draw.text(((x0 + x1) / 2, (y0 + y1) / 2), s, font=font, fill=fill, anchor='mm')


def dot(draw: ImageDraw.ImageDraw, center: tuple[int, int], r: int, fill) -> None:
    x, y = center
    draw.ellipse((x - r, y - r, x + r, y + r), fill=fill)


@dataclass
class Button:
    """A touch button.  ``action`` runs when it is tapped (an async function, or None).

    With ``confirm`` set, the first tap only arms it: it turns amber and shows the
    confirm text, and a second tap within the confirm time runs the action."""

    key: str
    box: Box
    label: str
    action: Callable[[], Any] | None = None
    style: str = 'neutral'
    enabled: bool = True
    confirm: str | None = None
    font_size: int = 28
    sublabel: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def hit(self, x: int, y: int, slop: int = 6) -> bool:
        x0, y0, x1, y1 = self.box
        return x0 - slop <= x <= x1 + slop and y0 - slop <= y <= y1 + slop

    def draw(self, draw: ImageDraw.ImageDraw, fonts: Fonts, armed: bool = False, busy: bool = False) -> None:
        fill, outline, ink = BUTTON_STYLES['armed' if armed else self.style]
        if not self.enabled or busy:
            fill, outline, ink = _dim(fill), _dim(outline), _dim(ink)
        draw.rounded_rectangle(self.box, radius=10, fill=fill, outline=outline, width=2)
        x0, y0, x1, y1 = self.box
        label = self.confirm if armed and self.confirm else self.label
        size = self.font_size if not armed else min(self.font_size, 26)
        font = fit_font(draw, fonts, label, size, x1 - x0 - 20, bold=True)
        if self.sublabel and not armed:
            small = fonts.get(16)
            mid = (y0 + y1) / 2
            draw.text(((x0 + x1) / 2, mid - 2), label, font=font, fill=ink, anchor='md')
            draw.text(((x0 + x1) / 2, mid + 6), self.sublabel, font=small, fill=_dim(ink, .75), anchor='ma')
        else:
            center_text(draw, self.box, label, font, ink)


def _dim(color, factor: float = .45):
    return tuple(round(c * factor + BG[i] * (1 - factor)) for i, c in enumerate(color[:3]))
