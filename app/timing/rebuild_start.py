"""Work out start times again from the raw read log.

Use it when the race start trigger was wrong (pressed early, late or never) and
the true start time is known::

    python -m app.timing.rebuild_start --start 2026-12-18T09:00:00-05:00 --output starts.csv

For every tag read in start line mode it gives:

* ``first_read``: the first read at or after the start time.  This is what
  OTReader reports after a trigger at that moment, and is the default.
* ``last_read``: the last read before the tag left the field.  For people already
  standing at the line this is closer to when they crossed it (``--use last``).

It only reads the log: OTReader can be running, and its events are not changed.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TextIO

from app.clock import datetime_to_us, iso_us

OUTPUT_COLUMNS = ['epc', 'start_time', 'seconds_after_start', 'method', 'first_read', 'last_read', 'reads',
                  'antenna', 'note']
NOT_READ_AFTER_START = 'not read after the start time'


class RebuildError(Exception):
    """The request cannot be carried out; the message says why."""


@dataclass
class TagStart:
    epc: str
    first_us: int | None  # None = only read before the start time
    last_us: int
    reads: int
    antenna: str  # of the chosen read


@dataclass
class Result:
    tags: list[TagStart]
    markers: list[tuple[str, int]]  # race_start / race_reset rows in the period
    bad_rows: int


def log_files(directory: Path, from_us: int, to_us: int) -> list[Path]:
    """Day files that can hold reads of the period (one extra day each side for clock differences)."""
    if not directory.is_dir():
        raise RebuildError(f'{directory} is not a directory')
    first, last = iso_us(from_us - 86_400_000_000)[:10], iso_us(to_us + 86_400_000_000)[:10]
    files = [p for p in sorted(directory.glob('reads-*.csv')) if first <= p.stem.removeprefix('reads-') <= last]
    if not files:
        raise RebuildError(f'no read log files for {iso_us(from_us)[:10]} in {directory}')
    return files


def rebuild(files: Iterable[Path], start_us: int, until_us: int, before_s: float = 600.0, gap_s: float = 3.0,
            use: str = 'first') -> Result:
    """Find each tag's start.  Tags read only in the *before_s* seconds before the start are
    included without a start time."""
    from_us = start_us - int(before_s * 1e6)
    low, high = iso_us(from_us), iso_us(until_us)  # fixed-width UTC strings compare in time order
    reads: dict[str, list[tuple[int, str]]] = {}
    markers = []
    bad = 0
    for path in files:
        with path.open(newline='', encoding='utf-8', errors='replace') as fh:
            for row in csv.DictReader(fh):
                stamp = row.get('timestamp') or ''
                if len(stamp) != len(low):
                    bad += 1  # a line cut short by a crash
                    continue
                if not low <= stamp <= high:
                    continue
                try:
                    t = datetime_to_us(datetime.fromisoformat(stamp))
                except ValueError:
                    bad += 1
                    continue
                if row['record'] in ('race_start', 'race_reset'):
                    markers.append((row['record'], t))
                elif row['record'] == 'read' and row['purpose'] == 'timing' and row['mode'] == 'start_line':
                    reads.setdefault(row['epc'], []).append((t, row['antenna']))

    tags = []
    gap_us = int(gap_s * 1e6)
    for epc, seen in reads.items():
        seen.sort()
        after = [r for r in seen if r[0] >= start_us]
        if not after:
            tags.append(TagStart(epc, None, seen[-1][0], 0, seen[-1][1]))
            continue
        # The first visit to the line after the start ends at the first long silence.
        end = next((i for i in range(1, len(after)) if after[i][0] - after[i - 1][0] >= gap_us), len(after))
        last = after[end - 1]
        tags.append(TagStart(epc, after[0][0], last[0], end, (after[0] if use == 'first' else last)[1]))

    def order(tag: TagStart) -> tuple[bool, int, str]:
        chosen = tag.first_us if use == 'first' and tag.first_us is not None else tag.last_us
        return tag.first_us is None, chosen, tag.epc

    tags.sort(key=order)
    return Result(tags, sorted(markers, key=lambda m: m[1]), bad)


def write_csv(result: Result, start_us: int, use: str, fh: TextIO) -> None:
    writer = csv.writer(fh, lineterminator='\n')
    writer.writerow(OUTPUT_COLUMNS)
    for tag in result.tags:
        if tag.first_us is None:
            writer.writerow([tag.epc, '', '', '', '', iso_us(tag.last_us), 0, tag.antenna, NOT_READ_AFTER_START])
            continue
        chosen = tag.first_us if use == 'first' else tag.last_us
        writer.writerow([tag.epc, iso_us(chosen), f'{(chosen - start_us) / 1e6:.3f}', f'{use}_read',
                         iso_us(tag.first_us), iso_us(tag.last_us), tag.reads, tag.antenna, ''])


def _time(text: str) -> int:
    try:
        return datetime_to_us(datetime.fromisoformat(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f'{text!r}: {exc}. Use e.g. 2026-12-18T09:00:00-05:00 or 2026-12-18T14:00:00Z') from None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Work out start times again from the raw read log')
    ap.add_argument('--start', type=_time, required=True, help='true start time, ISO 8601 with timezone')
    ap.add_argument('--until', type=_time, help='ignore reads after this time (default: 12 hours after the start)')
    ap.add_argument('--reads', type=Path, default=Path('data/reads'), help='read log directory (default data/reads)')
    ap.add_argument('--use', choices=['first', 'last'], default='first',
                    help='start_time = first read after the start (default), or last read before leaving the line')
    ap.add_argument('--gap', type=float, default=3.0, help='seconds of silence after which a tag has left (default 3)')
    ap.add_argument('--output', type=Path, help='CSV file to write (default: print it)')
    ap.add_argument('--force', action='store_true', help='replace the output file if it exists')
    args = ap.parse_args(argv)
    until = args.until or args.start + int(timedelta(hours=12).total_seconds() * 1e6)
    if until <= args.start:
        ap.error('--until must be after --start')
    if args.gap <= 0:
        ap.error('--gap must be positive')
    try:
        if args.output and args.output.exists() and not args.force:
            raise RebuildError(f'{args.output} already exists; use --force to replace it')
        result = rebuild(log_files(args.reads, args.start, until), args.start, until, gap_s=args.gap, use=args.use)
        if not result.tags:
            raise RebuildError(f'no start line reads from 10 minutes before {iso_us(args.start)} until {iso_us(until)}')
        if args.output:
            with args.output.open('w', newline='') as fh:
                write_csv(result, args.start, args.use, fh)
        else:
            write_csv(result, args.start, args.use, sys.stdout)
    except (RebuildError, OSError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1

    missing = sum(t.first_us is None for t in result.tags)
    print(f'{len(result.tags) - missing} tags started after {iso_us(args.start)}'
          + (f'; written to {args.output}' if args.output else ''), file=sys.stderr)
    if missing:
        print(f'WARNING: {missing} tags were read in the 10 minutes before the start but not after it. They are listed '
              'last, without a start time. If there are many, the start time may be too late.', file=sys.stderr)
    for record, t in result.markers:
        offset = (t - args.start) / 1e6
        print(f"Logged {record} at {iso_us(t)} ({abs(offset):.1f} s {'after' if offset >= 0 else 'before'} the start)",
              file=sys.stderr)
    if result.bad_rows:
        print(f'WARNING: skipped {result.bad_rows} unreadable rows', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
