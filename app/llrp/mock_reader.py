"""A mock LLRP reader that plays a race scenario from a YAML file.

It listens on the LLRP port like a real reader, so an unmodified OTReader can be
tested end to end without hardware.  Two scenarios are supported:

* ``start_line``: every tag is read within a short period (e.g. 1000 tags in two
  minutes), one to a few reads per tag.
* ``finish_line``: tags cross over a long period (e.g. 30 minutes) with crossing
  times drawn from a normal distribution, each crossing being a full RSSI pass.

In antenna test mode (OTReader's own test ROSpec) the reader instead reports one
test tag, number 9999, from every antenna for as long as the test runs.

The scenario starts when OTReader starts reading in the matching mode, and plays
in real time.  With ``start_line.waiting_tags`` set, the reader first reports that
many tags continuously (people standing at the start) until Enter is pressed,
which starts the race.  The true time of every crossing is written to a CSV file, which
can be compared with OTReader's events (``app.timing.calibration`` reads it too).

Run::

    python -m app.llrp.mock_reader --config mock_reader.yaml
    python -m app.llrp.mock_reader --config mock_reader.yaml --scenario start_line

The LLRP protocol itself is implemented by :mod:`app.llrp.simulator`.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import os
import random
import sys
import termios
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.clock import iso_us
from app.llrp.configuration import ROSPEC_ID_FINISH_LINE, ROSPEC_ID_START_LINE, ROSPEC_ID_TEST
from app.llrp.simulator import SimTagRead, SimulatedReader, SimulatorOptions

log = logging.getLogger(__name__)

EPC_HEX_DIGITS = 24  # EPC-96
ROSPEC_IDS = {'start_line': ROSPEC_ID_START_LINE, 'finish_line': ROSPEC_ID_FINISH_LINE}
EXIT_GRACE_S = 3.0  # with --exit-when-done: time for the last reads to reach OTReader
ScenarioName = Literal['start_line', 'finish_line']


class MockConfigError(Exception):
    """Raised when the mock reader's YAML file is missing or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', validate_default=True)


class MockReaderConfig(_Strict):
    host: str = '127.0.0.1'
    port: int = Field(default=5084, ge=0, le=65535)
    impinj: bool = True
    antennas: list[int] = Field(default=[1, 2], min_length=1)
    clock_offset_ms: float = 0.0

    @field_validator('antennas')
    @classmethod
    def _check_antennas(cls, v: list[int]) -> list[int]:
        if any(a < 1 or a > 32 for a in v) or len(set(v)) != len(v):
            raise ValueError('antenna IDs must be unique and between 1 and 32')
        return v


class TagsConfig(_Strict):
    count: int = Field(default=1000, ge=1, le=100_000)
    epc_prefix: str = Field(default='3008', pattern=r'^[0-9A-Fa-f]*$')
    first_number: int = Field(default=1, ge=0)

    @model_validator(mode='after')
    def _check_fits(self) -> 'TagsConfig':
        digits = len(str(self.first_number + self.count - 1))
        if len(self.epc_prefix) + digits > EPC_HEX_DIGITS:
            raise ValueError(f'epc_prefix plus the tag number must fit in {EPC_HEX_DIGITS} hex digits')
        return self

    def epc(self, number: int) -> str:
        """EPC ending in the tag number in decimal digits, so it is easy to recognise."""
        return f'{self.epc_prefix.upper()}{number:0{EPC_HEX_DIGITS - len(self.epc_prefix)}d}'

    def epcs(self) -> list[str]:
        return [self.epc(n) for n in range(self.first_number, self.first_number + self.count)]


class AntennaTestConfig(_Strict):
    tag_number: int = Field(default=9999, ge=0)
    read_interval_seconds: float = Field(default=0.1, ge=0.01, le=60)  # per antenna
    rssi_dbm: float = Field(default=-50.0, ge=-90, le=0)


class _ScenarioConfig(_Strict):
    start_delay_seconds: float = Field(default=2.0, ge=0)
    duration_seconds: float = Field(gt=0, le=86_400)
    distribution: Literal['uniform', 'normal']
    mean_seconds: float | None = None  # normal only; None = middle of the duration
    stddev_seconds: float | None = Field(default=None, gt=0)  # normal only; None = duration / 6
    missed_tag_probability: float = Field(default=0.0, ge=0, le=1)
    peak_rssi_dbm: float = Field(ge=-90, le=0)
    peak_rssi_stddev_db: float = Field(default=4.0, ge=0, le=20)

    @model_validator(mode='after')
    def _check_mean(self) -> '_ScenarioConfig':
        if self.mean_seconds is not None and not 0 <= self.mean_seconds <= self.duration_seconds:
            raise ValueError('mean_seconds must be between 0 and duration_seconds')
        return self

    def crossing_seconds(self, rng: random.Random) -> float:
        """Draw one crossing time within [0, duration_seconds]."""
        if self.distribution == 'uniform':
            return rng.uniform(0, self.duration_seconds)
        mean = self.duration_seconds / 2 if self.mean_seconds is None else self.mean_seconds
        stddev = self.duration_seconds / 6 if self.stddev_seconds is None else self.stddev_seconds
        while True:  # truncated normal; the mean is inside the range, so this ends quickly
            t = rng.gauss(mean, stddev)
            if 0 <= t <= self.duration_seconds:
                return t


class StartLineConfig(_ScenarioConfig):
    duration_seconds: float = Field(default=120.0, gt=0, le=86_400)
    distribution: Literal['uniform', 'normal'] = 'uniform'
    peak_rssi_dbm: float = Field(default=-55.0, ge=-90, le=0)
    min_reads_per_tag: int = Field(default=1, ge=1, le=1000)
    max_reads_per_tag: int = Field(default=3, ge=1, le=1000)
    time_in_field_seconds: float = Field(default=3.0, ge=0, le=600)
    waiting_tags: int = Field(default=0, ge=0)  # standing at the start until Enter is pressed; 0 = no such phase
    waiting_read_interval_seconds: float = Field(default=0.25, ge=0.01, le=60)

    @model_validator(mode='after')
    def _check_reads(self) -> 'StartLineConfig':
        if self.max_reads_per_tag < self.min_reads_per_tag:
            raise ValueError('max_reads_per_tag must be >= min_reads_per_tag')
        return self


class FinishLineConfig(_ScenarioConfig):
    duration_seconds: float = Field(default=1800.0, gt=0, le=86_400)
    distribution: Literal['uniform', 'normal'] = 'normal'
    peak_rssi_dbm: float = Field(default=-45.0, ge=-90, le=0)
    pass_seconds: float = Field(default=1.2, gt=0, le=30)
    read_interval_ms: float = Field(default=25.0, ge=1, le=1000)
    rssi_noise_db: float = Field(default=1.5, ge=0, le=20)
    missed_read_probability: float = Field(default=0.1, ge=0, lt=1)


class MockConfig(_Strict):
    scenario: ScenarioName
    seed: int | None = None
    truth_file: str | None = 'mock_truth.csv'
    reader: MockReaderConfig = Field(default_factory=MockReaderConfig)
    tags: TagsConfig = Field(default_factory=TagsConfig)
    start_line: StartLineConfig = Field(default_factory=StartLineConfig)
    finish_line: FinishLineConfig = Field(default_factory=FinishLineConfig)
    antenna_test: AntennaTestConfig = Field(default_factory=AntennaTestConfig)

    @model_validator(mode='after')
    def _check_waiting(self) -> 'MockConfig':
        if self.start_line.waiting_tags > self.tags.count:
            raise ValueError('start_line.waiting_tags must not exceed tags.count')
        if len(self.tags.epc(self.antenna_test.tag_number)) > EPC_HEX_DIGITS:
            raise ValueError(f'tags.epc_prefix plus antenna_test.tag_number must fit in {EPC_HEX_DIGITS} hex digits')
        return self

    @property
    def active(self) -> StartLineConfig | FinishLineConfig:
        return self.start_line if self.scenario == 'start_line' else self.finish_line


def parse_mock_config(data: Any, source: str = '<config>') -> MockConfig:
    if not isinstance(data, dict):
        raise MockConfigError(f'{source} must be a YAML mapping at the top level')
    try:
        return MockConfig.model_validate(data)
    except ValidationError as exc:
        lines = [f"  - {'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()]
        raise MockConfigError(f'Invalid configuration in {source}:\n' + '\n'.join(lines)) from None


def load_mock_config(path: str | Path, scenario: str | None = None) -> MockConfig:
    """Load the YAML file; *scenario* overrides the one it selects."""
    try:
        data = yaml.safe_load(Path(path).read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError) as exc:
        raise MockConfigError(f'Cannot read {path}: {exc}') from None
    except yaml.YAMLError as exc:
        raise MockConfigError(f'{path} is not valid YAML: {exc}') from None
    if scenario and isinstance(data, dict):
        data['scenario'] = scenario
    return parse_mock_config(data, str(path))


# ------------------------------------------------------------------ schedule


@dataclass
class Crossing:
    """One tag crossing.  All times are microseconds after the scenario starts."""

    epc: str
    antenna: int
    truth_us: int  # what OTReader should report: first read (start) or RSSI peak (finish)
    reads: list[SimTagRead]  # empty = the reader missed this tag
    waiting: bool = False  # standing at the start, and read continuously, until it crosses


def build_schedule(cfg: MockConfig, rng: random.Random) -> list[Crossing]:
    """Generate every crossing of the configured scenario, ordered by true time."""
    sc = cfg.active
    crossings = []
    for epc in cfg.tags.epcs():
        t_us = int(sc.crossing_seconds(rng) * 1e6)
        antenna = rng.choice(cfg.reader.antennas)
        peak_rssi = min(0.0, max(-90.0, rng.gauss(sc.peak_rssi_dbm, sc.peak_rssi_stddev_db)))
        if isinstance(sc, StartLineConfig):
            n = rng.randint(sc.min_reads_per_tag, sc.max_reads_per_tag)
            later = sorted(rng.uniform(0, sc.time_in_field_seconds) for _ in range(n - 1))
            reads = [SimTagRead(epc=epc, antenna=antenna, rssi=round(peak_rssi + rng.gauss(0, 1.5), 2),
                                timestamp_us=t_us + int(dt * 1e6)) for dt in [0.0, *later]]
        else:
            t_us += int(sc.pass_seconds / 2 * 1e6)  # the first pass begins at 0, not before it
            reads = SimulatedReader.make_pass(
                epc, t_us, antenna=antenna, duration_s=sc.pass_seconds, interval_ms=sc.read_interval_ms,
                peak_rssi=peak_rssi, noise_db=sc.rssi_noise_db, floor_dbm=-90.0, rng=rng)
            reads = [r for r in reads if rng.random() >= sc.missed_read_probability]
        if rng.random() < sc.missed_tag_probability:
            reads = []
        crossings.append(Crossing(epc, antenna, t_us, reads))
    crossings.sort(key=lambda c: c.truth_us)
    if isinstance(sc, StartLineConfig):
        # People standing at the line are the first to cross it.
        for c in [c for c in crossings if c.reads][:sc.waiting_tags]:
            c.waiting = True
    return crossings


# -------------------------------------------------------------------- player


@dataclass
class ScenarioResult:
    crossings: int
    tags_read: int
    reads_sent: int
    reads_lost: int  # due while OTReader was disconnected or not reading
    waiting_reads_sent: int = 0  # reads of waiting tags before they crossed


async def wait_for_enter() -> None:
    """Wait until Enter is pressed in the terminal."""
    loop = asyncio.get_running_loop()
    pressed: asyncio.Future[bytes] = loop.create_future()
    fd = sys.stdin.fileno()
    if os.isatty(fd):
        termios.tcflush(fd, termios.TCIFLUSH)  # ignore an Enter typed before the tags were waiting

    def finish(data: bytes) -> None:
        if not pressed.done():
            pressed.set_result(data)

    def read() -> None:
        try:
            data = os.read(fd, 1024)
        except OSError:
            data = b''
        try:
            loop.call_soon_threadsafe(finish, data)
        except RuntimeError:
            pass  # the loop has already closed

    # A daemon thread, so a pending read never blocks Ctrl+C.
    threading.Thread(target=read, name='wait-for-enter', daemon=True).start()
    if not await pressed:
        raise MockConfigError('start_line.waiting_tags needs a terminal to read the Enter key from')


def antenna_test_active(sim: SimulatedReader) -> bool:
    spec = sim.active_rospec()
    return spec is not None and spec.ROSpecID == ROSPEC_ID_TEST


async def play_antenna_test(cfg: MockConfig, sim: SimulatedReader) -> None:
    """Report the test tag from every antenna whenever OTReader's antenna test is running."""
    test = cfg.antenna_test
    epc = cfg.tags.epc(test.tag_number)
    running = False
    while True:
        active = antenna_test_active(sim)
        if active != running:
            running = active
            if active:
                log.info('Antenna test started: reporting tag %s from antennas %s', epc,
                         ', '.join(map(str, cfg.reader.antennas)))
            else:
                log.info('Antenna test stopped')
        if active:
            await sim.inject_reads([SimTagRead(epc=epc, antenna=a, rssi=round(test.rssi_dbm + random.gauss(0, 1.5), 2))
                                    for a in cfg.reader.antennas])
        await asyncio.sleep(test.read_interval_seconds if active else 0.05)


class ScenarioPlayer:
    """Plays a schedule through a :class:`SimulatedReader` in real time."""

    def __init__(self, cfg: MockConfig, sim: SimulatedReader,
                 start_signal: Callable[[], Awaitable[None]] = wait_for_enter) -> None:
        self.cfg = cfg
        self.sim = sim
        self.start_signal = start_signal
        self._clock_base_us = 0  # set when play() begins
        self.crossings = build_schedule(cfg, random.Random(cfg.seed))

    async def wait_until_reading(self) -> None:
        """Wait for OTReader to start reading in the scenario's mode."""
        wanted = ROSPEC_IDS[self.cfg.scenario]
        log.info('Waiting for OTReader to connect and start reading in %s mode', self.cfg.scenario)
        warned = None
        while True:
            spec = self.sim.active_rospec()
            active = spec.ROSpecID if spec is not None else None
            if active == wanted:
                return
            if active not in (None, ROSPEC_ID_TEST, warned):
                log.warning('OTReader is reading with ROSpec %d, but the %s scenario needs %d: switch OTReader to '
                            '%s mode', active, self.cfg.scenario, wanted, self.cfg.scenario)
            warned = active
            await asyncio.sleep(0.05)

    def _now_us(self) -> int:
        """UTC that never steps during a run, even if the host clock does (seen under WSL)."""
        return self._clock_base_us + time.monotonic_ns() // 1000

    async def _send(self, read: SimTagRead) -> int:
        """Send a scenario read.  Returns 0 if it is lost, which includes antenna test mode."""
        if antenna_test_active(self.sim):
            return 0
        return await self.sim.inject_reads([read])

    def _waiting_read(self, crossing: Crossing, timestamp_us: int) -> SimTagRead:
        rssi = round(crossing.reads[0].rssi + random.gauss(0, 1.5), 2)
        return SimTagRead(epc=crossing.epc, antenna=crossing.antenna, rssi=rssi, timestamp_us=timestamp_us)

    async def _wait_at_start(self, waiting: list[Crossing]) -> int:
        """Report the waiting tags in turn until the start signal.  Returns reads sent."""
        interval = self.cfg.start_line.waiting_read_interval_seconds
        log.info('%d tags are waiting at the start. Press Enter to start the race', len(waiting))
        signal = asyncio.ensure_future(self.start_signal())
        begin = time.monotonic()
        sent = i = 0
        try:
            while not signal.done():
                sent += await self._send(
                    self._waiting_read(waiting[i % len(waiting)], self._now_us() + self.sim.opts.clock_offset_us))
                i += 1
                delay = begin + i * interval / len(waiting) - time.monotonic()
                await asyncio.wait({signal}, timeout=max(0.0, delay))
            signal.result()  # raise if the signal failed
        finally:
            signal.cancel()
        log.info('Race started after %.0f s (%d reads of waiting tags sent)', time.monotonic() - begin, sent)
        return sent

    async def play(self) -> ScenarioResult:
        self._clock_base_us = time.time_ns() // 1000 - time.monotonic_ns() // 1000
        waiting = [c for c in self.crossings if c.waiting]
        waiting_sent = 0
        if waiting:
            waiting_sent = await self._wait_at_start(waiting)
        else:
            await asyncio.sleep(self.cfg.active.start_delay_seconds)
        start_us = self._now_us()
        start_mono = time.monotonic()
        offset_us = self.sim.opts.clock_offset_us
        duration = max((r.timestamp_us for c in self.crossings for r in c.reads), default=0) / 1e6
        log.info('Scenario %s started: %d tags over %.0f s', self.cfg.scenario, len(self.crossings), duration)

        schedule = [(r, False) for c in self.crossings for r in c.reads]
        # Waiting tags stay in the field until they cross.
        step_us = int(self.cfg.start_line.waiting_read_interval_seconds * 1e6)
        schedule += [(self._waiting_read(c, t), True) for c in waiting for t in range(0, c.truth_us, step_us)]
        schedule.sort(key=lambda item: item[0].timestamp_us)
        sent: Counter[str] = Counter()
        lost = 0
        next_progress = 10.0
        try:
            for read, is_waiting in schedule:
                delay = start_mono + read.timestamp_us / 1e6 - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                ok = await self._send(replace(read, timestamp_us=start_us + read.timestamp_us + offset_us))
                if is_waiting:
                    waiting_sent += ok
                else:
                    sent[read.epc] += ok
                lost += 1 - ok
                elapsed = time.monotonic() - start_mono
                if elapsed >= next_progress:
                    log.info('%4.0f s: %d of %d tags read, %d reads sent, %d lost',
                             elapsed, len(+sent), len(self.crossings), sent.total(), lost)
                    next_progress = elapsed + 10.0
        finally:
            # Also after Ctrl+C, so an interrupted run can still be compared.
            self._write_truth(start_us, sent, time.monotonic() - start_mono)
        result = ScenarioResult(len(self.crossings), len(+sent), sent.total(), lost, waiting_sent)
        log.info('Scenario %s finished: %d of %d tags read, %d reads sent, %d lost (OTReader not reading)',
                 self.cfg.scenario, result.tags_read, result.crossings, result.reads_sent, result.reads_lost)
        return result

    def _write_truth(self, start_us: int, sent: Counter[str], elapsed_s: float) -> None:
        if not self.cfg.truth_file:
            return
        path = Path(self.cfg.truth_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('w', newline='') as fh:
            writer = csv.writer(fh)
            writer.writerow(['epc', 'truth', 'scenario', 'antenna', 'reads_sent', 'waiting'])
            for c in self.crossings:
                if c.truth_us <= elapsed_s * 1e6 or sent[c.epc]:
                    writer.writerow([c.epc, iso_us(start_us + c.truth_us), self.cfg.scenario, c.antenna,
                                     sent[c.epc], int(c.waiting)])
        log.info('True crossing times written to %s', path)


def make_reader(cfg: MockConfig) -> SimulatedReader:
    r = cfg.reader
    return SimulatedReader(r.host, r.port, SimulatorOptions(
        impinj=r.impinj, connected_antennas=list(r.antennas), max_antennas=max(4, *r.antennas),
        impinj_model_name='Mock LLRP reader', serial='MOCK-0001', clock_offset_us=int(r.clock_offset_ms * 1000)))


async def run(cfg: MockConfig, exit_when_done: bool = False) -> None:
    sim = make_reader(cfg)
    player = ScenarioPlayer(cfg, sim)
    await sim.start()
    log.info('Mock LLRP reader listening on %s:%d', sim.host, sim.port)
    antenna_test = asyncio.create_task(play_antenna_test(cfg, sim), name='antenna-test')
    try:
        await player.wait_until_reading()
        await player.play()
        if exit_when_done:
            await asyncio.sleep(EXIT_GRACE_S)
        else:
            log.info('Reader stays online; press Ctrl+C to stop')
            await asyncio.Event().wait()
    finally:
        antenna_test.cancel()
        await sim.stop()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Mock LLRP reader that plays a start or finish line scenario')
    ap.add_argument('--config', default='mock_reader.yaml', help='scenario YAML file (default mock_reader.yaml)')
    ap.add_argument('--scenario', choices=list(ROSPEC_IDS), help='override the scenario selected in the file')
    ap.add_argument('--exit-when-done', action='store_true', help='stop after the scenario instead of staying online')
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        asyncio.run(run(load_mock_config(args.config, args.scenario), args.exit_when_done))
    except KeyboardInterrupt:
        pass
    except (MockConfigError, OSError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
