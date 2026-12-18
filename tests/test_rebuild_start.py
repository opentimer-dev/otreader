"""Tests for app/timing/rebuild_start.py."""

import asyncio
import csv

import pytest

from app.clock import ManualClock, iso_us
from app.persistence.read_log import ReadLog
from app.timing.rebuild_start import NOT_READ_AFTER_START, main
from test_mock_reader import play, read_truth, to_us, waiting_config
from test_processor import T0, obs

S = 1_000_000


@pytest.fixture
def reads(tmp_path):
    """Log with: WAIT at the line until 4 s, RUN crossing at 10 s and back at 60 s, GONE only before."""
    log = ReadLog(tmp_path / 'reads', ManualClock(start_us=T0 - 5 * S))
    log.add_marker('race_start', 'start_line')  # pressed 5 s early
    log.add_reads([obs('WAIT', T0 + t * S // 2, antenna=1 + (t == 8)) for t in range(-8, 9)], 'timing', 'start_line')
    log.add_reads([obs('GONE', T0 - 2 * S), obs('OLD', T0 - 3600 * S)], 'timing', 'start_line')
    log.add_reads([obs('RUN', T0 + t) for t in (60 * S, 10 * S, 11 * S)], 'timing', 'start_line')
    log.add_reads([obs('FINISH', T0 + 5 * S)], 'timing', 'finish_line')
    log.add_reads([obs('TEST', T0 + 5 * S)], 'test', None)
    log._write_pending()
    with open(log.current_file, 'a') as fh:
        fh.write('read,2026-')
    return tmp_path / 'reads'


def run(reads, *extra):
    out = reads.parent / 'starts.csv'
    code = main(['--reads', str(reads), '--start', iso_us(T0), '--output', str(out), *extra])
    with out.open(newline='') as fh:
        return code, {r['epc']: r for r in csv.DictReader(fh)}


def test_first_read_after_the_start(reads, capsys):
    code, got = run(reads)
    assert code == 0 and list(got) == ['WAIT', 'RUN', 'GONE']  # in start order; other modes and old reads left out
    assert got['WAIT']['start_time'] == iso_us(T0) and got['WAIT']['method'] == 'first_read'
    assert got['RUN']['seconds_after_start'] == '10.000' and got['RUN']['reads'] == '2'
    assert got['GONE']['start_time'] == '' and got['GONE']['note'] == NOT_READ_AFTER_START
    err = capsys.readouterr().err
    assert '2 tags started' in err and '1 tags were read in the 10 minutes before' in err
    assert 'race_start' in err and '5.0 s before the start' in err and 'skipped 1 unreadable' in err


def test_last_read_before_leaving(reads):
    _, got = run(reads, '--use', 'last')
    assert got['WAIT']['start_time'] == iso_us(T0 + 4 * S) and got['WAIT']['antenna'] == '2'
    assert got['RUN']['start_time'] == iso_us(T0 + 11 * S)  # not the return at 60 s


def test_until_and_gap(reads):
    _, got = run(reads, '--until', iso_us(T0 + 5 * S))
    assert list(got) == ['WAIT', 'GONE']
    _, got = run(reads, '--force', '--use', 'last', '--gap', '100')
    assert got['RUN']['start_time'] == iso_us(T0 + 60 * S)


def test_existing_output_is_kept_unless_forced(reads, capsys):
    out = reads.parent / 'starts.csv'
    out.write_text('mine')
    args = ['--reads', str(reads), '--start', iso_us(T0), '--output', str(out)]
    assert main(args) == 1 and out.read_text() == 'mine'
    assert 'already exists' in capsys.readouterr().err
    assert main([*args, '--force']) == 0 and out.read_text() != 'mine'


def test_problems_are_explained(reads, tmp_path, capsys):
    assert main(['--reads', str(tmp_path / 'nope'), '--start', iso_us(T0)]) == 1
    assert 'is not a directory' in capsys.readouterr().err
    assert main(['--reads', str(reads), '--start', iso_us(T0 + 10 * 86_400 * S)]) == 1
    assert 'no read log files' in capsys.readouterr().err
    assert main(['--reads', str(reads), '--start', iso_us(T0 + 3600 * S)]) == 1
    assert 'no start line reads' in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(['--start', '2026-12-18T09:00:00'])  # no timezone
    assert 'timezone' in capsys.readouterr().err


async def test_button_pressed_early_is_recovered(tmp_path):
    """The case OTReader's events cannot recover: waiting tags were already in cooldown."""
    async def gun(client):
        await client.post('/api/v1/race/start')
        await asyncio.sleep(1)

    _, got = await play(tmp_path, waiting_config(tmp_path / 't.csv'), 50, 'start_line', start_signal=gun, race=False)
    truth = read_truth(tmp_path / 't.csv')
    wrong = [e for e in got if to_us(e['timestamp']) != to_us(truth[e['epc']]['truth'])]
    assert len(wrong) == 20
    gun_us = min(to_us(t['truth']) for t in truth.values())
    out = tmp_path / 'starts.csv'
    base = ['--reads', str(tmp_path / 'data' / 'reads'), '--start', iso_us(gun_us), '--output', str(out)]
    assert main([*base, '--use', 'last']) == 0
    with out.open(newline='') as fh:
        rebuilt = {r['epc']: r['start_time'] for r in csv.DictReader(fh)}
    assert len(rebuilt) == 50 and all(to_us(t) == to_us(truth[epc]['truth']) for epc, t in rebuilt.items())
