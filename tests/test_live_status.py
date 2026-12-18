"""Tests for the tags per second history (app/timing/live_status.py)."""

from app.clock import ManualClock
from app.models import ReportPurpose
from app.timing.live_status import LiveStatus
from test_processor import T0, obs


def add(live, *epcs):
    live.add([obs(e, T0) for e in epcs], ReportPurpose.TIMING)


def test_rate_counts_different_tags_in_each_complete_second():
    clock = ManualClock()
    live = LiveStatus(clock)
    add(live, 'A', 'A', 'B')
    add(live, 'B', 'C')
    assert sum(live.rate()['tags']) == 0  # the current second is not complete yet
    clock.advance(1)
    add(live, 'A')
    clock.advance(2)
    rate = live.rate()
    assert len(rate['tags']) == len(rate['reads']) == 120
    assert rate['tags'][-3:] == [3, 1, 0] and rate['reads'][-3:] == [5, 1, 0]
    live.reset()
    assert live.rate() == rate


def test_rate_keeps_only_the_last_120_seconds():
    clock = ManualClock()
    live = LiveStatus(clock)
    for i in range(500):
        add(live, *(f'T{k}' for k in range(i % 7)), 'X')
        clock.advance(1)
    assert live.rate()['tags'] == [i % 7 + 1 for i in range(380, 500)]
    assert len(live._seconds) <= 122
    clock.advance(119)
    assert live.rate()['tags'] == [499 % 7 + 1] + [0] * 119
    clock.advance(1)
    assert sum(live.rate()['tags']) == 0
