"""Tests for the raw read log (app/persistence/read_log.py)."""

import csv
import os

import pytest

from app.clock import ManualClock
from app.persistence import read_log
from app.persistence.read_log import COLUMNS, ReadLog
from conftest import wait_for
from test_integration import EPC, connected, running
from test_processor import T0, obs

DAY_US = 86_400_000_000


def rows(path):
    with open(path, newline='') as fh:
        return list(csv.DictReader(fh))


def make_log(tmp_path, **kw):
    return ReadLog(tmp_path / 'reads', ManualClock(start_us=T0), **kw)


def test_rows_are_split_by_utc_day_and_appended_after_restart(tmp_path):
    for _ in range(2):  # second round = restart on the same files
        rl = make_log(tmp_path)
        rl.start()
        rl.add_reads([obs('A', T0), obs('B', T0 + DAY_US)], 'timing', 'start_line')
        rl.stop()
        assert rl.status()['healthy'] and rl.written == 2
    files = sorted((tmp_path / 'reads').iterdir())
    assert len(files) == 2
    assert [[r['epc'] for r in rows(f)] for f in files] == [['A', 'A'], ['B', 'B']]
    assert files[0].read_text().splitlines()[0] == ','.join(COLUMNS)


def test_torn_last_line_does_not_damage_the_next_row(tmp_path):
    rl = make_log(tmp_path)
    rl.add_reads([obs('A', T0)], 'timing', 'start_line')
    rl._write_pending()
    with open(rl.current_file, 'a') as fh:
        fh.write('read,2026-')
    rl.add_reads([obs('B', T0)], 'timing', 'start_line')
    rl._write_pending()
    got = rows(rl.current_file)
    assert len(got) == 3 and got[0]['epc'] == 'A' and got[2]['epc'] == 'B'


def test_failed_write_is_retried_without_loss_or_duplicates(tmp_path, monkeypatch):
    rl = make_log(tmp_path)
    rl.add_reads([obs('A', T0)], 'timing', 'start_line')

    def broken(fd):
        raise OSError('disk error')

    with monkeypatch.context() as m:
        m.setattr(os, 'fsync', broken)
        with pytest.raises(OSError):
            rl._write_pending()
    rl.add_reads([obs('B', T0)], 'timing', 'start_line')
    rl._write_pending()
    assert [r['epc'] for r in rows(rl.current_file)] == ['A', 'B']


async def test_low_disk_space_pauses_logging_and_recovers(tmp_path):
    rl = make_log(tmp_path, min_free_mb=10**9)
    rl.start()
    rl.add_reads([obs('A', T0)], 'timing', 'start_line')
    await wait_for(lambda: rl.last_error)
    assert 'free on disk' in rl.last_error and not rl.status()['healthy']
    assert list((tmp_path / 'reads').iterdir()) == []
    rl.min_free_bytes = 0
    await wait_for(lambda: rl.status()['healthy'])
    rl.stop()
    assert rl.written == 1


def test_buffer_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(read_log, 'MAX_BUFFERED', 3)
    rl = make_log(tmp_path)
    rl.add_reads([obs('A', T0)] * 5, 'timing', 'start_line')
    assert rl.status()['rows_waiting'] == 3 and rl.status()['rows_dropped'] == 2


async def test_disabled(tmp_path, sim):
    async with running(tmp_path, sim.port, application={'mode': 'start_line', 'read_log': False}) as (svc, client, _):
        await connected(svc)
        await client.post('/api/v1/reader/start')
        await sim.inject_read(EPC)
        await wait_for(svc.repo.event_count)
        assert not (await client.get('/health')).json()['read_log']['enabled']
    assert not (tmp_path / 'data' / 'reads').exists()


async def test_full_stack_logs_every_read_and_the_race_start(tmp_path, sim):
    async with running(tmp_path, sim.port, application={'mode': 'start_line'}) as (svc, client, _):
        await connected(svc)
        await client.post('/api/v1/reader/start')
        seen = svc.engine.counters
        await sim.inject_read(EPC, rssi=-51.25, antenna=2)  # before the race
        await wait_for(lambda: seen['observations'] == 1)
        await client.post('/api/v1/race/start')
        for _ in range(3):  # one event, then two reads in cooldown
            await sim.inject_read(EPC)
        await wait_for(lambda: seen['observations'] == 4)
        assert seen['suppressed_cooldown'] == 2
        await client.post('/api/v1/race/reset')
        await client.post('/api/v1/test/start')
        await sim.inject_read(EPC)
        await wait_for(lambda: seen['test_observations'] == 1)
        assert (await client.get('/health')).json()['read_log'] == {
            'enabled': True, 'healthy': True, 'last_error': None}
    got = [r for f in sorted((tmp_path / 'data' / 'reads').iterdir()) for r in rows(f)]
    assert [(r['record'], r['purpose']) for r in got] == [
        ('read', 'timing'), ('race_start', ''), ('read', 'timing'), ('read', 'timing'), ('read', 'timing'),
        ('race_reset', ''), ('read', 'test')]
    assert (got[0]['epc'], got[0]['antenna'], float(got[0]['rssi']), got[0]['mode']) == (EPC, '2', -51.25, 'start_line')
