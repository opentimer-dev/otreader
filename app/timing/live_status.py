"""Live antenna activity: what each antenna is reading now, in every mode.

Fed by every read (timing and antenna test).  Display only: nothing here affects timing.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from app.clock import Clock, iso_us
from app.models import Observation, ReportPurpose

RECENT_READS = 12
RATE_SECONDS = 120


@dataclass
class AntennaActivity:
    reads: int = 0
    tags: set[str] = field(default_factory=set)
    last_rssi: float | None = None
    peak_rssi: float | None = None
    last_mono: float = 0.0


class LiveStatus:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._seconds: dict[int, tuple[set[str], list[int]]] = {}  # monotonic second -> (tags, [reads])
        self.reset()

    def reset(self) -> None:
        """Start again: clears peaks, counts and recent reads (not the rate history)."""
        self.since_us = self._clock.now_us()
        self._antennas: dict[int | None, AntennaActivity] = {}
        self._tags: set[str] = set()
        self._recent: deque[tuple[Observation, ReportPurpose]] = deque(maxlen=RECENT_READS)

    def add(self, observations: list[Observation], purpose: ReportPurpose) -> None:
        now = self._clock.monotonic()
        second = int(now)
        if second not in self._seconds:
            self._seconds[second] = (set(), [0])
            for old in [s for s in self._seconds if s < second - RATE_SECONDS]:
                del self._seconds[old]
        tags, reads = self._seconds[second]
        tags.update(o.epc for o in observations)
        reads[0] += len(observations)
        for o in observations:
            a = self._antennas.setdefault(o.antenna, AntennaActivity())
            a.reads += 1
            a.tags.add(o.epc)
            a.last_mono = now
            a.last_rssi = o.rssi
            if o.rssi is not None and (a.peak_rssi is None or o.rssi > a.peak_rssi):
                a.peak_rssi = o.rssi
            self._tags.add(o.epc)
            self._recent.append((o, purpose))

    def rate(self) -> dict[str, Any]:
        """Different tags and reads in each of the last complete seconds, oldest first."""
        current = int(self._clock.monotonic())
        seconds = [self._seconds.get(s, (set(), [0])) for s in range(current - RATE_SECONDS, current)]
        return {'seconds': RATE_SECONDS, 'tags': [len(tags) for tags, _ in seconds],
                'reads': [reads[0] for _, reads in seconds]}

    def view(self) -> dict[str, Any]:
        now = self._clock.monotonic()
        return {
            'since': iso_us(self.since_us),
            'total_reads': sum(a.reads for a in self._antennas.values()),
            'unique_tags': len(self._tags),
            'per_antenna': [
                {
                    'antenna': antenna,
                    'reads': a.reads,
                    'unique_tags': len(a.tags),
                    'last_rssi': a.last_rssi,
                    'peak_rssi': a.peak_rssi,
                    'last_read_age_ms': round((now - a.last_mono) * 1000),
                }
                for antenna, a in sorted(self._antennas.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))
            ],
            'recent_reads': [
                {
                    'timestamp': iso_us(o.timestamp_us),
                    'antenna': o.antenna,
                    'epc': o.epc,
                    'rssi': o.rssi,
                    'phase_angle_deg': o.phase_angle_deg,
                    'doppler_hz': o.doppler_hz,
                    'purpose': purpose.value,
                }
                for o, purpose in reversed(self._recent)
            ],
        }
