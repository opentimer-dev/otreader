"""Touchscreen display for OTReader (800x480, e.g. the Raspberry Pi 7" display).

    python -m display --config config.yaml
    python -m display --config config.yaml --png /tmp/display.png    # no display: write PNG frames

Reads the ``display`` section of OTReader's configuration file, and the API port
and key from its ``api`` section.  Runs until SIGINT or SIGTERM.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

from PIL import Image

from app.config import AppConfig, ConfigError, load_config
from display.app import DisplayApp
from display.client import Api
from display.framebuffer import Framebuffer, PngOutput
from display.host import host_reader
from display.screens import HEIGHT, WIDTH
from display.system import force_time_sync, system_reader
from display.touch import TouchInput
from display.ui import BG, Fonts

log = logging.getLogger('display')

RETRY_SECONDS = 1.0  # the display starts early in the boot, possibly before the framebuffer is there


def api_url(config: AppConfig) -> str:
    if config.display.api_url:
        return config.display.api_url
    host = config.api.host
    if host in ('0.0.0.0', '::', ''):
        host = '127.0.0.1'
    elif ':' in host:
        host = f'[{host}]'
    return f'http://{host}:{config.api.port}'


async def keep_framebuffer(app: DisplayApp, path: str) -> None:
    """Open the framebuffer, and open it again if it fails (e.g. not there yet at boot)."""
    last_error = None
    while True:
        if app.output is None:
            try:
                app.output = Framebuffer(path)
                last_error = None
                app.redraw()
            except OSError as exc:
                if str(exc) != last_error:
                    log.error('Cannot open framebuffer %s: %s; retrying every %.0f s', path, exc, RETRY_SECONDS)
                    last_error = str(exc)
        await asyncio.sleep(RETRY_SECONDS)


async def run(config: AppConfig, png: str | None, touch: bool) -> None:
    cfg = config.display
    output = PngOutput(png) if png else None
    api = Api(api_url(config), config.api.api_key)
    web_port = None if config.api.host in ('127.0.0.1', '::1', 'localhost') else config.api.port
    app = DisplayApp(api, output, fonts=Fonts(cfg.font, cfg.font_bold), rotate=cfg.rotate,
                     refresh_seconds=cfg.refresh_seconds, confirm_seconds=cfg.confirm_seconds, web_port=web_port,
                     host_reader=host_reader(cfg.network_mode_file, cfg.wifi_interface),
                     system_reader=system_reader(cfg.wifi_interface), time_sync=force_time_sync)
    log.info('Display started: OTReader at %s, output %s', api.base_url, png or cfg.framebuffer)
    tasks = [asyncio.create_task(app.run())]
    if not png:
        tasks.append(asyncio.create_task(keep_framebuffer(app, cfg.framebuffer)))
    if touch:
        tasks.append(asyncio.create_task(TouchInput(cfg.touch_device, (WIDTH, HEIGHT), cfg.rotate, app.tap).run()))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    done, _ = await asyncio.wait([asyncio.create_task(stop.wait()), *tasks], return_when=asyncio.FIRST_COMPLETED)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for task in done:
        if task in tasks and task.exception():
            raise task.exception()
    if app.output is not None:  # leave a blank screen, not a frozen one
        try:
            app.output.show(Image.new('RGB', tuple(app.output.size), BG))
        finally:
            app.output.close()
    await api.close()
    log.info('Display stopped')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='otreader-display', description=__doc__.split('\n\n')[0])
    parser.add_argument('--config', default='config.yaml', help='OTReader configuration file')
    parser.add_argument('--png', help='write frames to this PNG file instead of the framebuffer')
    parser.add_argument('--no-touch', action='store_true', help='do not read the touchscreen')
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2
    logging.basicConfig(level=config.application.log_level, format='%(asctime)s %(levelname)-8s [%(name)s] %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)  # it logs every request at INFO
    asyncio.run(run(config, args.png, touch=not args.no_touch))
    return 0


if __name__ == '__main__':
    sys.exit(main())
