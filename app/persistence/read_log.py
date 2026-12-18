"""Raw read log: every tag read, appended to one CSV file per UTC day.

Unlike the event log this keeps reads that produced no event (cooldown, antenna
test), so a start can be worked out again afterwards whatever the operator did.
Race start and reset triggers are written in sequence with the reads.

Files are ``<data_directory>/reads/reads-YYYY-MM-DD.csv`` and are never deleted.
Writing happens on a background thread and never delays or stops timing: if the
disk fails, reads are kept in memory and retried.  Logging pauses while free
space is below a limit, because the event database is normally on the same disk.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import shutil
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from app.clock import Clock, iso_us
from app.models import Observation

log = logging.getLogger(__name__)

COLUMNS = ['record', 'timestamp', 'epc', 'antenna', 'rssi', 'purpose', 'mode', 'host_received_at',
           'timestamp_source', 'seen_count', 'channel', 'phase_deg', 'doppler_hz']
WRITE_INTERVAL_S = 0.5
MAX_BUFFERED = 500_000  # rows held while the disk is failing


class ReadLog:
    def __init__(self, directory: Path, clock: Clock, enabled: bool = True, min_free_mb: int = 500) -> None:
        self.directory = Path(directory)
        self.enabled = enabled
        self.min_free_bytes = min_free_mb * 1024 * 1024
        self._clock = clock
        self._rows: deque[tuple[int, tuple[Any, ...]]] = deque()  # (host time in us, row)
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self.written = 0
        self.dropped = 0
        self.last_error: str | None = None
        self.current_file: str | None = None

    def start(self) -> None:
        if self.enabled:
            self._thread = threading.Thread(target=self._run, name='read-log', daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        """Write everything still buffered and stop (blocking)."""
        self._stopping.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
        if self._rows:
            log.error('%d raw read(s) could not be written before shutdown', len(self._rows))

    # ------------------------------------------------------------ event loop side

    def add_reads(self, observations: list[Observation], purpose: str, mode: str | None) -> None:
        for o in observations:
            self._append(o.host_received_us, (
                'read', iso_us(o.timestamp_us), o.epc, o.antenna, o.rssi, purpose, mode, iso_us(o.host_received_us),
                str(o.timestamp_source), o.seen_count, o.channel_index, o.phase_angle_deg, o.doppler_hz))

    def add_marker(self, record: str, mode: str) -> None:
        now = self._clock.now_us()
        self._append(now, (record, iso_us(now), '', '', '', '', mode, iso_us(now), '', '', '', '', ''))

    def _append(self, host_us: int, row: tuple[Any, ...]) -> None:
        if not self.enabled:
            return
        if len(self._rows) >= MAX_BUFFERED:
            self.dropped += 1
            return
        self._rows.append((host_us, row))

    # ------------------------------------------------------------ writer thread

    def _run(self) -> None:
        while True:
            stopping = self._stopping.wait(WRITE_INTERVAL_S)
            try:
                self._write_pending()
                if self.last_error is not None:
                    log.info('Raw read log is working again')
                    self.last_error = None
            except Exception as exc:
                message = f'{type(exc).__name__}: {exc}'
                if message != self.last_error:  # once per problem, not twice a second
                    log.error('Raw read log failed (timing is not affected): %s', message)
                self.last_error = message
            if stopping:
                return

    def _write_pending(self) -> None:
        count = len(self._rows)  # rows added meanwhile wait for the next round
        if not count:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.directory).free < self.min_free_bytes:
            raise OSError(f'less than {self.min_free_bytes // (1024 * 1024)} MB free on disk; raw reads are not logged')
        batch = [self._rows[i] for i in range(count)]
        by_day: dict[str, list[tuple[Any, ...]]] = {}
        for host_us, row in batch:
            by_day.setdefault(time.strftime('%Y-%m-%d', time.gmtime(host_us / 1e6)), []).append(row)
        for day, rows in by_day.items():
            self._append_to_file(self.directory / f'reads-{day}.csv', rows)
            for _ in rows:  # only after they are on disk; rows arrive in day order
                self._rows.popleft()
            self.written += len(rows)

    def _append_to_file(self, path: Path, rows: list[tuple[Any, ...]]) -> None:
        text = io.StringIO()
        writer = csv.writer(text, lineterminator='\n')
        with path.open('a+b') as fh:
            size = fh.seek(0, os.SEEK_END)
            if size == 0:
                writer.writerow(COLUMNS)
            else:
                fh.seek(size - 1)
                if fh.read(1) != b'\n':  # a crash or full disk cut the last line short
                    text.write('\n')
            writer.writerows(rows)
            try:
                fh.write(text.getvalue().encode())
                fh.flush()
                os.fsync(fh.fileno())
            except OSError:
                os.ftruncate(fh.fileno(), size)  # so the retry does not duplicate rows
                raise
        self.current_file = str(path)

    def status(self) -> dict[str, Any]:
        return {
            'enabled': self.enabled,
            'healthy': self.last_error is None and self.dropped == 0,
            'file': self.current_file,
            'rows_written': self.written,
            'rows_waiting': len(self._rows),
            'rows_dropped': self.dropped,
            'last_error': self.last_error,
        }
