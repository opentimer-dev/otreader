"""Poll OTReader once per second for new reports and print them.

By default this follows **timing events** (one per tag crossing) through the
event log's sequence cursor::

    GET /api/v1/events?order_by=sequence&after_sequence=<last seen>

so no event is missed or printed twice, however many arrive between polls
(pages are fetched until caught up).  With ``--test`` it follows the raw tag
reads of antenna test mode instead (``GET /api/v1/test/reports``).

Examples::

    python -m clients.poll_events --url http://192.168.8.10:2000
    python -m clients.poll_events --from-start --json > events.jsonl
    python -m clients.poll_events --state-file last_seq.txt     # resume after restarts
    python -m clients.poll_events --test                         # raw antenna-test reads

Starting position (timing events): new events only (default), ``--from-start``
for the whole history, ``--after N`` after a given sequence, or ``--state-file``
to resume where the previous run stopped.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from clients.antenna_test import ClientError, MiddlewareClient

PAGE_SIZE = 500


class EventPoller:
    """Follows the timing event log by sequence number."""

    def __init__(self, client: MiddlewareClient, after: int, state_file: Path | None = None) -> None:
        self.client = client
        self.after = after
        self.state_file = state_file

    @classmethod
    def starting_position(cls, client: MiddlewareClient, args: argparse.Namespace) -> int:
        if args.after is not None:
            return args.after
        if args.state_file and Path(args.state_file).exists():
            try:
                return int(Path(args.state_file).read_text().strip() or 0)
            except ValueError:
                raise ClientError(f"state file {args.state_file} does not contain a sequence number") from None
        if args.from_start:
            return 0
        # Default: only events created from now on.
        latest = client.get("/events", order_by="sequence", order="desc", limit=1)["events"]
        return latest[0]["sequence"] if latest else 0

    def poll(self) -> list[dict[str, Any]]:
        """Fetch every event after the cursor (all pages) and advance the cursor."""
        new: list[dict[str, Any]] = []
        while True:
            page = self.client.get("/events", order_by="sequence", after_sequence=self.after, limit=PAGE_SIZE)
            events = page["events"]
            if not events:
                if not new and self.after > 0:
                    self._check_log_reset()
                break
            new.extend(events)
            self.after = events[-1]["sequence"]
            if len(events) < PAGE_SIZE:
                break
        if new and self.state_file:
            tmp = self.state_file.with_name(self.state_file.name + ".tmp")
            tmp.write_text(f"{self.after}\n")
            tmp.replace(self.state_file)  # atomic: never a half-written position
        return new

    def _check_log_reset(self) -> None:
        """If the middleware's event log is now shorter than our cursor (e.g. a new data
        directory), start again from the beginning instead of waiting forever."""
        latest = self.client.get("/events", order_by="sequence", order="desc", limit=1)["events"]
        head = latest[0]["sequence"] if latest else 0
        if head < self.after:
            print(f"warning: event log restarted (latest sequence {head} < {self.after}); following from the start",
                  file=sys.stderr)
            self.after = 0


class TestReportPoller:
    """Follows raw antenna-test reads (only produced while test mode is active)."""

    __test__ = False  # not a pytest class

    def __init__(self, client: MiddlewareClient) -> None:
        self.client = client
        # Start at the newest buffered report so only new reads are shown.
        self.after = client.get("/test/reports", after_sequence=0, limit=1)["last_sequence"]
        self.active: bool | None = None

    def poll(self) -> list[dict[str, Any]]:
        new: list[dict[str, Any]] = []
        while True:
            data = self.client.get("/test/reports", after_sequence=self.after, limit=PAGE_SIZE)
            if data["last_sequence"] < self.after:  # buffer restarted
                self.after = 0
                continue
            if data.get("truncated"):
                print("warning: some test reports were dropped from the buffer between polls", file=sys.stderr)
            if data["test_mode_active"] != self.active:
                self.active = data["test_mode_active"]
                print(f"[antenna test mode {'ACTIVE' if self.active else 'not active'}]", file=sys.stderr)
            new.extend(data["reports"])
            self.after = data["next_after_sequence"]
            if len(data["reports"]) < PAGE_SIZE:
                break
        return new


def format_event(e: dict[str, Any]) -> str:
    rssi = f"{e['peak_rssi']:.1f} dBm" if e.get("peak_rssi") is not None else "-"
    return (f"#{e['sequence']:<6} {e['timestamp']}  {e['epc']}  {e['mode']:<11} ant {e.get('antenna')!s:<3} "
            f"{rssi:>10}  {e['observation_count']:>4} reads  {e['estimation_method']} ({e['confidence']})")


def format_test_report(r: dict[str, Any]) -> str:
    rssi = f"{r['rssi']:.1f} dBm" if r.get("rssi") is not None else "-"
    return f"#{r['sequence']:<7} {r.get('timestamp')}  {r['epc']}  ant {r.get('antenna')!s:<3} {rssi:>10}"


def run(args: argparse.Namespace, client: MiddlewareClient, out: TextIO = sys.stdout,
        sleep: Callable[[float], None] = time.sleep, max_polls: int | None = None) -> int:
    def connect() -> tuple[EventPoller | TestReportPoller, str]:
        if args.test:
            return TestReportPoller(client), "antenna-test reports"
        start = EventPoller.starting_position(client, args)
        return EventPoller(client, start, Path(args.state_file) if args.state_file else None), \
            f"timing events after sequence {start}"

    # The middleware may not be up yet (e.g. both started at boot): keep trying.
    warned = False
    while True:
        try:
            poller, what = connect()
            break
        except ClientError as exc:
            if "cannot reach middleware" not in str(exc):
                raise  # e.g. bad API key or bad state file: retrying will not help
            if not warned:
                print(f"waiting for middleware: {exc}", file=sys.stderr)
                warned = True
            try:
                sleep(args.interval)
            except KeyboardInterrupt:
                return 0
    fmt = format_test_report if args.test else format_event
    print(f"Polling {args.url} every {args.interval:g}s for {what} (Ctrl+C to stop)", file=sys.stderr)

    polls = 0
    failing = False
    next_at = time.monotonic()
    try:
        while max_polls is None or polls < max_polls:
            polls += 1
            try:
                items = poller.poll()
                if failing:
                    print("reconnected to middleware", file=sys.stderr)
                failing = False
            except ClientError as exc:
                if not failing:  # report once per outage, keep polling
                    print(f"warning: {exc}; retrying every {args.interval:g}s", file=sys.stderr)
                failing = True
                items = []
            for item in items:
                print(json.dumps(item, separators=(",", ":")) if args.json else fmt(item), file=out)
            out.flush()
            # Fixed-rate schedule: polls stay 1 s apart regardless of how long a poll took.
            next_at += args.interval
            delay = next_at - time.monotonic()
            if delay < 0:
                next_at = time.monotonic()
                delay = 0
            if max_polls is None or polls < max_polls:
                sleep(delay)
    except KeyboardInterrupt:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Poll OTReader for new timing events (or antenna-test reports)")
    ap.add_argument("--url", default=os.environ.get("OTREADER_URL", "http://127.0.0.1:8000"),
                    help="middleware base URL (env OTREADER_URL)")
    ap.add_argument("--api-key", default=os.environ.get("OTREADER_API_KEY"), help="API key (env OTREADER_API_KEY)")
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between polls (default 1)")
    ap.add_argument("--json", action="store_true", help="print each item as a JSON line")
    ap.add_argument("--test", action="store_true", help="follow raw antenna-test reads instead of timing events")
    start = ap.add_mutually_exclusive_group()
    start.add_argument("--from-start", action="store_true", help="print the whole event history first")
    start.add_argument("--after", type=int, help="start after this event sequence number")
    ap.add_argument("--state-file", help="remember the last sequence here and resume from it on restart")
    args = ap.parse_args(argv)
    if args.interval <= 0:
        ap.error("--interval must be positive")
    if args.test and (args.from_start or args.after is not None or args.state_file):
        ap.error("--from-start/--after/--state-file apply to timing events, not --test")
    client = MiddlewareClient(args.url, args.api_key, timeout=10)
    try:
        return run(args, client)
    except ClientError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
