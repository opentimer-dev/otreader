"""Operating mode switch on a GPIO pin (Raspberry Pi), read once at startup.

The switch connects the pin to ground, so the pin is read with the internal
pull-up resistor: low (0) means start line mode, high (1) means finish line
mode.  With nothing connected the pin reads high, so finish line.

The pin is read a few times a few milliseconds apart and the majority wins, so
a spike on a long cable cannot pick the wrong mode.  If the pin cannot be read
(no GPIO hardware, no gpiod package, no access), OTReader logs why and uses the
mode it would have used without the switch.
"""

from __future__ import annotations

import errno
import glob
import logging
import time
from typing import Any

from app.config import ModeSwitchConfig, OperatingMode

log = logging.getLogger(__name__)

CONSUMER = 'otreader-mode-switch'
SETTLE_SECONDS = 0.01  # time for the pull-up to charge the line before the first read
SAMPLES = 5
SAMPLE_SECONDS = 0.002


def find_line(gpiod: Any, pin: int, chip: str) -> tuple[str, int]:
    """The chip path and line offset of BCM GPIO ``pin``.

    With ``chip`` auto, every chip is searched for the line named GPIO<pin>: the
    Raspberry Pi names its header lines that way, and the header chip is not
    gpiochip0 on every model and kernel."""
    if chip != 'auto':
        return chip, pin
    paths = sorted(glob.glob('/dev/gpiochip*'))
    if not paths:
        raise OSError('no /dev/gpiochip* devices (not a Raspberry Pi, or /dev is hidden from OTReader)')
    problems = []  # chips that could not be searched, so the answer is not 'no such line'
    denied = False
    for path in paths:
        try:
            with gpiod.Chip(path) as c:
                return path, c.line_offset_from_id(f'GPIO{pin}')
        except OSError as exc:
            if exc.errno == errno.ENOENT:  # the chip has no line of that name
                continue
            problems.append(f'{path}: {exc.strerror or exc}')
            denied |= exc.errno in (errno.EACCES, errno.EPERM)
        except ValueError as exc:
            problems.append(f'{path}: {exc}')
    if problems:
        hint = '; the user needs read/write access to /dev/gpiochip* (group gpio)' if denied else ''
        raise OSError(f'cannot search for line GPIO{pin}: {"; ".join(problems)}{hint}')
    raise OSError(f'no GPIO chip has a line named GPIO{pin} (searched {", ".join(paths)})')


def read_mode_switch(config: ModeSwitchConfig, gpiod: Any = None) -> OperatingMode | None:
    """The mode the switch selects, or None if it is disabled or cannot be read.  Blocks for ~20 ms."""
    if not config.enabled:
        return None
    if gpiod is None:
        try:
            import gpiod
        except ImportError:
            log.warning('Mode switch on GPIO %d not available: the gpiod package is not installed '
                        '(pip install gpiod)', config.gpio)
            return None
    try:
        line = gpiod.line
        path, offset = find_line(gpiod, config.gpio, config.chip)
        settings = gpiod.LineSettings(direction=line.Direction.INPUT, bias=line.Bias.PULL_UP)
        with gpiod.request_lines(path, consumer=CONSUMER, config={offset: settings}) as request:
            time.sleep(SETTLE_SECONDS)
            highs = 0
            for i in range(SAMPLES):
                if i:
                    time.sleep(SAMPLE_SECONDS)
                highs += request.get_value(offset) == line.Value.ACTIVE
    except Exception as exc:
        log.error('Mode switch on GPIO %d not available: %s: %s', config.gpio, type(exc).__name__, exc)
        return None
    high = highs * 2 > SAMPLES
    mode = OperatingMode.FINISH_LINE if high else OperatingMode.START_LINE
    log.info('Mode switch on GPIO %d (%s line %d) reads %d: %s mode', config.gpio, path, offset, int(high),
             mode.value)
    return mode
