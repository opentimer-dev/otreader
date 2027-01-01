"""Starting while the host clock is still wrong, as on a Raspberry Pi just after boot."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import httpx

from app import main
from app.clock import ManualClock
from app.main import create_app
from app.services import Services
from conftest import make_config, wait_for

NOW = 1_790_000_000_000_000
HOUR = 3_600_000_000


class BootClock(ManualClock):
    """Days behind until ``sync``."""

    def __init__(self) -> None:
        super().__init__(start_us=NOW - 72 * HOUR)
        self.synchronized: bool | None = False

    def status(self) -> dict:
        return {'synchronized': self.synchronized}

    def sync(self) -> None:
        self._now_us = NOW
        self.synchronized = True


@asynccontextmanager
async def running(tmp_path, clock: BootClock, **application):
    config = make_config(tmp_path, application=application)
    svc = Services(config, clock=clock)
    svc.host_clock_status = clock.status
    app = create_app(config, svc)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as client:
            yield svc, client


def interrupted_race(tmp_path, last_activity_us: int) -> None:
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data' / 'race_state.json').write_text(json.dumps({
        'last_activity_us': last_activity_us,
        'race': {'started_at_us': last_activity_us - HOUR, 'source': 'gpio'}}))


async def startup(client) -> str:
    r = await client.get('/api/v1/reader/status')
    assert r.status_code == 200
    return r.json()['startup']


async def test_api_is_up_while_waiting(tmp_path):
    clock = BootClock()
    async with running(tmp_path, clock) as (svc, client):
        assert await startup(client) == 'waiting_for_clock'
        r = await client.post('/api/v1/race/start')
        assert r.status_code == 503 and r.json()['error']['code'] == 'starting'
        assert 'clock' in r.json()['error']['message']
        assert (await client.get('/')).status_code == 200
        assert (await client.get('/health')).status_code == 200
        assert (await client.get('/ready')).status_code == 503
        clock.sync()
        await wait_for(lambda: svc.started)
        assert await startup(client) == 'ready'
        assert (await client.get('/api/v1/system/status')).status_code == 200


async def test_old_race_is_not_resumed_because_of_the_stale_clock(tmp_path):
    interrupted_race(tmp_path, NOW - 20 * HOUR)  # yesterday, but in the future for the stale clock
    clock = BootClock()
    async with running(tmp_path, clock) as (svc, _):
        await asyncio.sleep(0.05)
        clock.sync()
        await wait_for(lambda: svc.started)
        assert not svc.race_status()['started']


async def test_interrupted_race_is_resumed_after_the_wait(tmp_path):
    interrupted_race(tmp_path, NOW - 60_000_000)
    clock = BootClock()
    async with running(tmp_path, clock) as (svc, _):
        clock.sync()
        await wait_for(lambda: svc.started)
        assert svc.race_status()['started'] and svc.race_status()['recovered']


async def test_starts_anyway_without_a_time_source(tmp_path):
    clock = BootClock()
    async with running(tmp_path, clock, clock_wait_seconds=60) as (svc, _):
        await asyncio.sleep(0.05)
        assert not svc.started
        clock.advance(61)
        await wait_for(lambda: svc.started)


async def test_no_wait_when_synchronised_unknown_or_disabled(tmp_path):
    for synchronized, limit in ((True, 60), (None, 60), (False, 0)):
        clock = BootClock()
        clock.synchronized = synchronized
        async with running(tmp_path, clock, clock_wait_seconds=limit) as (svc, _):
            assert svc.started and not svc.background_start


async def test_stop_while_waiting(tmp_path):
    async with running(tmp_path, BootClock()) as (svc, _):
        pass
    assert not svc.started


async def test_failed_start_ends_the_process(tmp_path, monkeypatch):
    signals = []
    monkeypatch.setattr(main.signal, 'raise_signal', signals.append)
    clock = BootClock()
    async with running(tmp_path, clock) as (svc, _):
        async def fail():
            raise OSError('disk')
        svc.start = fail
        clock.sync()
        await wait_for(lambda: signals)
    assert signals == [main.signal.SIGTERM]
