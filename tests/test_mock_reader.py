"""Tests for the YAML-driven mock LLRP reader, including full runs against OTReader."""

import asyncio
import csv
import random
import statistics
from datetime import datetime
from pathlib import Path

import pytest

from app.clock import datetime_to_us
from app.config import load_config
from app.llrp.mock_reader import (
    MockConfigError, ScenarioPlayer, build_schedule, load_mock_config, make_reader, parse_mock_config,
    play_antenna_test,
)
from conftest import wait_for
from test_integration import connected, events, running

ROOT = Path(__file__).resolve().parent.parent


def config(scenario, count=300, truth_file=None, reader=None, **section):
    return parse_mock_config({
        'scenario': scenario, 'seed': 7, 'truth_file': truth_file, 'tags': {'count': count},
        'reader': {'port': 0, **(reader or {})}, scenario: section})


def schedule(cfg):
    return build_schedule(cfg, random.Random(cfg.seed))


# ------------------------------------------------------------------ YAML


def test_sample_files_are_valid_and_match():
    mock = load_mock_config(ROOT / 'mock_reader.yaml')
    ot = load_config(ROOT / 'config.mock.yaml')
    assert mock.scenario == ot.application.mode.value
    assert (mock.reader.host, mock.reader.port) == (ot.reader.host, ot.reader.port)
    assert mock.start_line.duration_seconds == 120
    assert mock.finish_line.duration_seconds == 1800 and mock.finish_line.distribution == 'normal'


def test_scenario_override():
    assert load_mock_config(ROOT / 'mock_reader.yaml', 'finish_line').scenario == 'finish_line'


@pytest.mark.parametrize('data, message', [
    ({'scenario': 'middle'}, 'scenario'),
    ({'scenario': 'start_line', 'start_line': {'durations': 5}}, 'start_line.durations'),
    ({'scenario': 'start_line', 'start_line': {'min_reads_per_tag': 4}}, 'max_reads_per_tag must be'),
    ({'scenario': 'finish_line', 'finish_line': {'mean_seconds': 9999}}, 'mean_seconds must be'),
    ({'scenario': 'finish_line', 'tags': {'epc_prefix': '3' * 23}}, 'must fit in 24'),
    ({'scenario': 'finish_line', 'reader': {'antennas': [1, 1]}}, 'must be unique'),
    ({'scenario': 'start_line', 'tags': {'count': 5}, 'start_line': {'waiting_tags': 6}}, 'must not exceed'),
    ({'scenario': 'start_line', 'tags': {'epc_prefix': '3' * 20}, 'antenna_test': {'tag_number': 99999}},
     'antenna_test.tag_number must fit'),
    (['scenario'], 'must be a YAML mapping'),
])
def test_invalid_config_is_explained(data, message):
    with pytest.raises(MockConfigError, match=message):
        parse_mock_config(data)


def test_unreadable_files_are_explained(tmp_path):
    with pytest.raises(MockConfigError, match='Cannot read'):
        load_mock_config(tmp_path / 'missing.yaml')
    bad = tmp_path / 'bad.yaml'
    bad.write_text('scenario: [')
    with pytest.raises(MockConfigError, match='not valid YAML'):
        load_mock_config(bad)


# -------------------------------------------------------------- schedules


def test_start_line_schedule():
    crossings = schedule(config('start_line', min_reads_per_tag=1, max_reads_per_tag=3))
    assert len({c.epc for c in crossings}) == 300
    assert all(len(c.epc) == 24 and 1 <= len(c.reads) <= 3 for c in crossings)
    assert all(0 <= c.truth_us <= 120e6 and c.reads[0].timestamp_us == c.truth_us for c in crossings)
    assert {c.antenna for c in crossings} == {1, 2}


def test_finish_line_crossings_are_normally_distributed():
    crossings = schedule(config('finish_line', count=5000, read_interval_ms=200))
    t = [c.truth_us / 1e6 - 0.6 for c in crossings]
    assert 0 <= min(t) and max(t) <= 1800
    dist = statistics.NormalDist(900, 300)
    # Compare the whole shape, not just mean and spread: a uniform draw fails this.
    t.sort()
    distance = max(abs(dist.cdf(x) - i / len(t)) for i, x in enumerate(t))
    assert distance < 0.03
    assert min(r.timestamp_us for c in crossings for r in c.reads) >= 0


def test_mean_outside_the_middle_is_truncated_to_the_duration():
    t = [c.truth_us / 1e6 for c in schedule(config('finish_line', mean_seconds=0, stddev_seconds=60))]
    assert 0 <= min(t) and statistics.median(t) < 60


def test_same_seed_repeats_the_run():
    assert schedule(config('finish_line', count=20)) == schedule(config('finish_line', count=20))


def test_missed_tags_have_no_reads():
    crossings = schedule(config('start_line', count=1000, missed_tag_probability=0.2))
    assert 140 < sum(not c.reads for c in crossings) < 260


# ------------------------------------------------- end to end with OTReader


def read_truth(path):
    with open(path, newline='') as fh:
        return {r['epc']: r for r in csv.DictReader(fh)}


def to_us(iso):
    return datetime_to_us(datetime.fromisoformat(iso))


async def play(tmp_path, cfg, expected, mode, between=None, start_signal=None, race=True):
    sim = make_reader(cfg)
    player = ScenarioPlayer(cfg, sim)
    await sim.start()
    try:
        # The truth is in reader time; a stepping host clock (WSL) must not trigger a correction.
        async with running(tmp_path, sim.port, application={'mode': mode},
                           timing={'clock_mode': 'reader'}) as (svc, client, _):
            await connected(svc)
            waiting = asyncio.create_task(player.wait_until_reading())
            assert (await client.post('/api/v1/reader/start')).status_code == 200
            if between:
                await between(client, waiting)
            await asyncio.wait_for(waiting, 5)
            if race and player.cfg.scenario == 'start_line':
                assert (await client.post('/api/v1/race/start')).status_code == 200
            if start_signal:
                player.start_signal = lambda: start_signal(client)
            result = await player.play()

            async def all_events():
                got = await events(client, limit=1000)
                return got if len(got) >= expected else None

            return result, await wait_for(all_events, timeout=10)
    finally:
        await sim.stop()


async def test_start_line_run_produces_one_exact_event_per_tag(tmp_path):
    truth_file = tmp_path / 'out' / 'truth.csv'
    cfg = config('start_line', count=300, truth_file=str(truth_file), start_delay_seconds=0, duration_seconds=2,
                 time_in_field_seconds=0.5)
    result, got = await play(tmp_path, cfg, 300, 'start_line')
    truth = read_truth(truth_file)
    assert result.tags_read == 300 and result.reads_lost == 0
    assert len(got) == len(truth) == 300
    assert all(to_us(e['timestamp']) == to_us(truth[e['epc']]['truth']) for e in got)


async def test_finish_line_run_estimates_the_true_peak(tmp_path):
    truth_file = tmp_path / 'truth.csv'
    cfg = config('finish_line', count=100, truth_file=str(truth_file), start_delay_seconds=0, duration_seconds=4)
    result, got = await play(tmp_path, cfg, 100, 'finish_line')
    truth = read_truth(truth_file)
    assert result.tags_read == 100 and len({e['epc'] for e in got}) == len(got) == 100
    errors = [abs(to_us(e['timestamp']) - to_us(truth[e['epc']]['truth'])) / 1000 for e in got]
    assert statistics.median(errors) < 30


async def test_waits_for_the_matching_mode(tmp_path, caplog):
    cfg = config('start_line', count=5, start_delay_seconds=0, duration_seconds=0.1, time_in_field_seconds=0)

    async def between(client, waiting):
        await wait_for(lambda: 'switch OTReader to start_line mode' in caplog.text)
        assert not waiting.done()
        assert (await client.put('/api/v1/reader/mode', json={'mode': 'start_line'})).status_code == 200

    result, got = await play(tmp_path, cfg, 5, 'finish_line', between)
    assert result.tags_read == 5 and {e['mode'] for e in got} == {'start_line'}


async def test_reads_while_not_reading_are_lost():
    cfg = config('start_line', count=10, start_delay_seconds=0, duration_seconds=0.1, time_in_field_seconds=0)
    result = await ScenarioPlayer(cfg, make_reader(cfg)).play()  # nothing connected
    assert result.reads_sent == result.tags_read == 0 and result.reads_lost >= 10


def test_waiting_tags_are_the_first_to_cross():
    crossings = schedule(config('start_line', waiting_tags=20, missed_tag_probability=0.1))
    waiting = [c for c in crossings if c.waiting]
    assert len(waiting) == 20 and all(c.reads for c in waiting)
    assert max(c.truth_us for c in waiting) < min(c.truth_us for c in crossings if c.reads and not c.waiting)


def waiting_config(truth_file):
    return config('start_line', count=50, truth_file=str(truth_file), duration_seconds=2, time_in_field_seconds=0,
                  waiting_tags=20, waiting_read_interval_seconds=0.1)


def final_errors_ms(got, truth):
    """Reported minus true time of each tag's latest event."""
    latest = {}
    for e in sorted(got, key=lambda e: e['sequence']):
        latest[e['epc']] = e
    return {epc: (to_us(e['timestamp']) - to_us(truth[epc]['truth'])) / 1000 for epc, e in latest.items()}


async def test_start_button_pressed_at_the_gun(tmp_path):
    async def gun(client):
        await asyncio.sleep(1)
        assert (await client.post('/api/v1/race/start')).json()['changed']

    result, got = await play(tmp_path, waiting_config(tmp_path / 't.csv'), 50, 'start_line', start_signal=gun, race=False)
    truth = read_truth(tmp_path / 't.csv')
    assert result.tags_read == 50 and result.reads_lost == 0 and result.waiting_reads_sent >= 100
    assert len(got) == 50 and {e['estimation_method'] for e in got} == {'first_observation'}
    errors = final_errors_ms(got, truth)
    assert all(errors[epc] == 0 for epc, t in truth.items() if t['waiting'] == '0')
    # Tags at the line are timed at the gun, within one read interval.
    at_gun = [to_us(e['timestamp']) for e in got if truth[e['epc']]['waiting'] == '1']
    assert len(at_gun) == 20 and max(at_gun) - min(at_gun) < 400_000


async def test_start_button_forgotten(tmp_path):
    async def gun(client):
        await asyncio.sleep(1)

    _, got = await play(tmp_path, waiting_config(tmp_path / 't.csv'), 50, 'start_line', start_signal=gun, race=False)
    truth = read_truth(tmp_path / 't.csv')
    errors = final_errors_ms(got, truth)
    assert len(errors) == 50 and set(errors.values()) == {0}  # every start recreated from last reads


async def test_start_button_pressed_late(tmp_path):
    async def gun(client):
        async def late():
            await asyncio.sleep(1.2)
            await client.post('/api/v1/race/start')
        gun.task = asyncio.create_task(late())

    _, got = await play(tmp_path, waiting_config(tmp_path / 't.csv'), 50, 'start_line', start_signal=gun, race=False)
    await gun.task
    errors = final_errors_ms(got, read_truth(tmp_path / 't.csv'))
    assert {e['estimation_method'] for e in got} == {'first_observation', 'last_observation'}
    # Only tags still standing at the line at the late press are off, and never by more than that wait.
    assert len(errors) == 50 and sum(v == 0 for v in errors.values()) >= 30


async def test_failed_start_signal_is_reported():
    cfg = config('start_line', waiting_tags=2)

    async def signal():
        raise MockConfigError('no terminal')

    with pytest.raises(MockConfigError, match='no terminal'):
        await ScenarioPlayer(cfg, make_reader(cfg), signal).play()


async def test_antenna_test_reports_tag_9999_from_every_antenna(tmp_path):
    """Started while the crowd waits: only the test tag is seen, then the crowd is read again."""
    cfg = config('start_line', count=20, reader={'antennas': [1, 2, 4]}, duration_seconds=0.2,
                 time_in_field_seconds=0, waiting_tags=20, waiting_read_interval_seconds=0.1)
    sim = make_reader(cfg)
    gun = asyncio.Event()
    player = ScenarioPlayer(cfg, sim, gun.wait)
    await sim.start()
    tester = asyncio.create_task(play_antenna_test(cfg, sim))
    try:
        async with running(tmp_path, sim.port, application={'mode': 'start_line'}) as (svc, client, _):
            await connected(svc)
            await client.post('/api/v1/reader/start')
            await player.wait_until_reading()
            playing = asyncio.create_task(player.play())
            await wait_for(lambda: svc.engine.counters['observations'] > 20)
            assert svc.test_buffer.last_sequence == 0

            assert (await client.post('/api/v1/test/start')).status_code == 200
            await wait_for(lambda: svc.test_buffer.last_sequence >= 30)
            reports = (await client.get('/api/v1/test/reports', params={'limit': 1000})).json()['reports']
            assert {r['epc'] for r in reports} == {'300800000000000000009999'}
            assert {r['antenna'] for r in reports} == {1, 2, 4}

            assert (await client.post('/api/v1/test/stop')).status_code == 200
            await asyncio.sleep(0.2)
            tested, timed = svc.test_buffer.last_sequence, svc.engine.counters['observations']
            await wait_for(lambda: svc.engine.counters['observations'] > timed + 20)
            assert svc.test_buffer.last_sequence == tested
            assert svc.inventory.get('300800000000000000009999') is None
            gun.set()
            assert (await asyncio.wait_for(playing, 5)).tags_read == 20
    finally:
        tester.cancel()
        await sim.stop()
