import asyncio

import pytest

from app.clock import ManualClock, TimestampSource
from app.config import OperatingMode, TimingConfig
from app.models import EstimationMethod, Observation, ReportPurpose
from app.timing.cooldown import CooldownTracker
from app.timing.inventory import Inventory
from app.timing.processor import TimingEngine
from app.timing.test_mode import TestReportBuffer

T0 = 1_790_000_000_000_000


def obs(epc, t, rssi=-50.0, antenna=1, source=TimestampSource.READER_UTC):
    return Observation(epc=epc, antenna=antenna, rssi=rssi, rssi_source="impinj_peak_rssi", timestamp_us=t,
                       timestamp_source=source, first_seen_us=t, last_seen_us=t, seen_count=1, channel_index=1,
                       phase_angle_deg=None, doppler_hz=None, rospec_id=None, host_received_us=t,
                       host_received_mono=0.0)


def pass_obs(epc, peak, n=21, interval=25_000):
    return [obs(epc, peak + (k - n // 2) * interval, rssi=-40 - 60 * (((k - n // 2) * interval) / 1e6) ** 2)
            for k in range(n)]


class Harness:
    def __init__(self, cooldown=300.0, window=2.0, fail_commits=0):
        self.clock = ManualClock()
        self.inventory = Inventory(CooldownTracker(cooldown, self.clock), self.clock)
        self.committed = []
        self.notified = []
        self.fail_commits = fail_commits
        self.test_buffer = TestReportBuffer(100)
        self.engine = TimingEngine(
            TimingConfig(cooldown_seconds=cooldown, finish_estimation_window_seconds=window),
            self.inventory, self.clock, self.commit, self.notified.append, self.test_buffer,
        )

    async def commit(self, event, observations, row):
        if self.fail_commits > 0:
            self.fail_commits -= 1
            raise OSError("disk full")
        self.committed.append((event, observations, row))
        return len(self.committed)


async def drain(h: Harness):
    await asyncio.wait_for(h.engine._wait_drained(), 5)


async def test_start_line_emits_immediately_with_reader_timestamp_and_cooldown():
    h = Harness()
    await h.engine.start()
    h.engine.start_race()
    h.engine.handle([obs("A", T0), obs("A", T0 + 1000), obs("B", T0 + 5)], ReportPurpose.TIMING, OperatingMode.START_LINE)
    await drain(h)
    events = [e for e, _, _ in h.committed]
    assert [e.epc for e in events] == ["A", "B"]
    assert events[0].timestamp_us == T0
    assert events[0].estimation_method == EstimationMethod.FIRST_OBSERVATION
    assert events[0].sequence == 1 and h.notified[0] is events[0]
    assert h.engine.counters["suppressed_cooldown"] == 1
    await h.engine.stop()


async def test_finish_line_pass_finalised_after_quiet_window():
    h = Harness(window=2.0)
    await h.engine.start()
    h.engine.handle(pass_obs("A", T0), ReportPurpose.TIMING, OperatingMode.FINISH_LINE)
    assert h.engine.finalize_due() == 0
    assert h.inventory.view(h.inventory.get("A"))["status"] == "tracking"
    h.clock.advance(1.9)
    assert h.engine.finalize_due() == 0
    h.clock.advance(0.2)
    assert h.engine.finalize_due() == 1
    await drain(h)
    (event, observations, row), = h.committed
    assert abs(event.timestamp_us - T0) < 1000
    assert event.estimation_method == EstimationMethod.RSSI_QUADRATIC_FIT
    assert len(observations) == 21 and row["cooldown_until_us"] is not None
    # Tag lingering near the line during cooldown: no new event.
    h.engine.handle(pass_obs("A", T0 + 10_000_000), ReportPurpose.TIMING, OperatingMode.FINISH_LINE)
    h.clock.advance(3)
    h.engine.finalize_due()
    await drain(h)
    assert len(h.committed) == 1
    await h.engine.stop()


async def test_cooldown_expiry_allows_new_event():
    h = Harness(cooldown=10, window=0.5)
    await h.engine.start()
    h.engine.start_race()
    h.engine.handle([obs("A", T0)], ReportPurpose.TIMING, OperatingMode.START_LINE)
    h.clock.advance(11)
    h.engine.handle([obs("A", T0 + 11_000_000)], ReportPurpose.TIMING, OperatingMode.START_LINE)
    await drain(h)
    assert len(h.committed) == 2
    await h.engine.stop()


async def test_remove_tag_makes_it_eligible_again():
    h = Harness()
    await h.engine.start()
    h.engine.start_race()
    h.engine.handle([obs("A", T0)], ReportPurpose.TIMING, OperatingMode.START_LINE)
    assert h.engine.remove_tag("A")
    h.engine.handle([obs("A", T0 + 1_000_000)], ReportPurpose.TIMING, OperatingMode.START_LINE)
    await drain(h)
    assert len(h.committed) == 2
    await h.engine.stop()


async def test_remove_tag_discards_open_pass():
    h = Harness()
    await h.engine.start()
    h.engine.handle(pass_obs("A", T0), ReportPurpose.TIMING, OperatingMode.FINISH_LINE)
    h.engine.remove_tag("A")
    h.clock.advance(5)
    assert h.engine.finalize_due() == 0
    await h.engine.stop()
    assert h.committed == []


async def test_test_observations_never_touch_timing():
    h = Harness()
    await h.engine.start()
    h.engine.handle([obs("A", T0), obs("B", T0)], ReportPurpose.TEST, None)
    h.clock.advance(5)
    h.engine.finalize_due()
    await h.engine.stop()
    assert h.committed == [] and len(h.inventory) == 0
    assert h.test_buffer.list()["summary"]["unique_tags"] == 2


async def test_pass_open_during_mode_switch_cannot_duplicate():
    h = Harness()
    await h.engine.start()
    h.engine.start_race()
    h.engine.handle(pass_obs("A", T0), ReportPurpose.TIMING, OperatingMode.FINISH_LINE)
    h.engine.handle([obs("A", T0 + 2_000_000)], ReportPurpose.TIMING, OperatingMode.START_LINE)
    h.clock.advance(5)
    h.engine.finalize_due()
    await drain(h)
    assert len(h.committed) == 1
    assert h.engine.counters["passes_discarded_cooldown"] == 1
    await h.engine.stop()


async def test_max_pass_duration_forces_finalisation():
    h = Harness(window=2.0)
    h.engine.config = h.engine.config.model_copy(update={"finish_max_pass_seconds": 5.0})
    await h.engine.start()
    for i in range(12):
        h.engine.handle([obs("A", T0 + i * 500_000, rssi=-50 + (i % 3))], ReportPurpose.TIMING, OperatingMode.FINISH_LINE)
        h.clock.advance(0.5)
    h.engine.finalize_due()
    await drain(h)
    assert len(h.committed) == 1
    assert h.committed[0][0].details["finalized_by"] == "max_duration"
    await h.engine.stop()


async def test_commit_failures_are_retried_not_lost():
    h = Harness(fail_commits=3)
    await h.engine.start()
    h.engine.start_race()
    h.engine.handle([obs("A", T0), obs("B", T0 + 1)], ReportPurpose.TIMING, OperatingMode.START_LINE)
    await asyncio.wait_for(h.engine._wait_drained(), 10)
    assert [e.epc for e, _, _ in h.committed] == ["A", "B"]  # order preserved
    assert h.engine.counters["commit_failures"] == 3
    await h.engine.stop()


async def test_stop_flushes_open_passes():
    h = Harness()
    await h.engine.start()
    h.engine.handle(pass_obs("A", T0), ReportPurpose.TIMING, OperatingMode.FINISH_LINE)
    await h.engine.stop()
    assert len(h.committed) == 1 and h.committed[0][0].details["finalized_by"] == "flush"


async def test_host_timestamp_events_are_labelled():
    h = Harness()
    await h.engine.start()
    h.engine.start_race()
    h.engine.handle([obs("A", T0, source=TimestampSource.HOST_RECEIVE)], ReportPurpose.TIMING, OperatingMode.START_LINE)
    await drain(h)
    ev = h.committed[0][0]
    assert ev.timestamp_source == TimestampSource.HOST_RECEIVE and ev.confidence.value == "low"
    await h.engine.stop()


@pytest.mark.parametrize("n", [1, 2])
async def test_sparse_finish_passes(n):
    h = Harness()
    await h.engine.start()
    h.engine.handle([obs("A", T0 + i * 50_000, rssi=-50 - i * 5) for i in range(n)], ReportPurpose.TIMING,
                    OperatingMode.FINISH_LINE)
    h.clock.advance(3)
    h.engine.finalize_due()
    await drain(h)
    ev = h.committed[0][0]
    assert ev.estimation_method == (EstimationMethod.SINGLE_OBSERVATION if n == 1 else EstimationMethod.STRONGEST_OF_TWO)
    assert ev.estimated is (n > 1)
    await h.engine.stop()


# ------------------------------------------------- start line and the race start trigger


def start(h, epc, t, **kw):
    h.engine.handle([obs(epc, t, **kw)], ReportPurpose.TIMING, OperatingMode.START_LINE)


async def test_before_the_race_the_last_read_is_reported_without_cooldown():
    h = Harness()
    await h.engine.start()
    for i in range(20):  # standing at the line for 10 s, then crossing
        start(h, 'A', T0 + i * 500_000, antenna=1 + i % 2)
        h.clock.advance(0.5)
        assert h.engine.finalize_due() == 0
    h.clock.advance(3)
    assert h.engine.finalize_due() == 1
    start(h, 'A', T0 + 60_000_000)  # comes back: reported again
    h.clock.advance(3)
    h.engine.finalize_due()
    await drain(h)
    events = [e for e, _, _ in h.committed]
    assert [e.timestamp_us for e in events] == [T0 + 19 * 500_000, T0 + 60_000_000]
    assert {e.estimation_method for e in events} == {EstimationMethod.LAST_OBSERVATION}
    assert events[0].observation_count == 20 and events[0].first_seen_us == T0 and events[0].antennas == [1, 2]
    assert h.committed[0][2]['cooldown_until_us'] is None and not h.inventory.in_cooldown('A')
    await h.engine.stop()


async def test_race_start_switches_waiting_tags_to_their_next_read():
    h = Harness()
    await h.engine.start()
    start(h, 'WAITING', T0)
    start(h, 'GONE', T0 + 1)  # crosses just before the trigger and is never read again
    h.engine.start_race()
    start(h, 'WAITING', T0 + 1_000_000)
    start(h, 'WAITING', T0 + 2_000_000)
    h.clock.advance(3)
    h.engine.finalize_due()
    await drain(h)
    got = [(e.epc, e.timestamp_us, e.estimation_method.value) for e, _, _ in h.committed]
    assert got == [('WAITING', T0 + 1_000_000, 'first_observation'), ('GONE', T0 + 1, 'last_observation')]
    assert h.inventory.in_cooldown('WAITING') and not h.inventory.in_cooldown('GONE')
    await h.engine.stop()


async def test_race_start_ignores_cooldowns_from_before_and_reset_restores_last_read():
    h = Harness()
    await h.engine.start()
    h.engine.start_race()
    start(h, 'A', T0)
    h.engine.reset_race()  # false start
    start(h, 'A', T0 + 1_000_000)
    h.clock.advance(3)
    h.engine.finalize_due()
    h.engine.start_race()
    start(h, 'A', T0 + 5_000_000)
    await drain(h)
    assert [e.estimation_method.value for e, _, _ in h.committed] == [
        'first_observation', 'last_observation', 'first_observation']
    await h.engine.stop()


async def test_stop_and_remove_handle_tags_at_the_start():
    h = Harness()
    await h.engine.start()
    start(h, 'A', T0)
    start(h, 'B', T0)
    assert h.engine.stats()['tags_at_start'] == 2
    h.engine.remove_tag('B')
    await h.engine.stop()
    assert [e.epc for e, _, _ in h.committed] == ['A']
