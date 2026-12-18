"""Tests for clients/poll_events.py against a stubbed OTReader API."""

import argparse
import io
import json

import httpx
import pytest

from clients.antenna_test import ClientError, MiddlewareClient
from clients.poll_events import run


def event(seq):
    return {"event_id": f"e{seq}", "sequence": seq, "epc": f"EPC{seq:04d}", "timestamp": "2026-10-27T10:00:00.000000Z",
            "mode": "finish_line", "antenna": 1, "peak_rssi": -40.0, "observation_count": 9,
            "estimation_method": "rssi_quadratic_fit", "confidence": "high"}


class FakeAPI:
    def __init__(self, n_events=0):
        self.events = [event(i) for i in range(1, n_events + 1)]
        self.down = False
        self.status = 200
        self.requests = []
        self.test_reports = []
        self.test_last = 0

    def add(self, n):
        start = self.events[-1]["sequence"] + 1 if self.events else 1
        self.events += [event(i) for i in range(start, start + n)]

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if self.down:
            raise httpx.ConnectError("refused")
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"code": "unauthorized", "message": "bad key"}})
        q = req.url.params
        if req.url.path.endswith("/events"):
            limit = int(q.get("limit", 100))
            if q.get("order") == "desc":
                return httpx.Response(200, json={"events": list(reversed(self.events))[:limit]})
            after = int(q.get("after_sequence", 0))
            return httpx.Response(200, json={"events": [e for e in self.events if e["sequence"] > after][:limit]})
        if req.url.path.endswith("/test/reports"):
            after, limit = int(q["after_sequence"]), int(q["limit"])
            items = [r for r in self.test_reports if r["sequence"] > after][:limit]
            return httpx.Response(200, json={
                "test_mode_active": True, "reports": items, "last_sequence": self.test_last,
                "next_after_sequence": items[-1]["sequence"] if items else after, "truncated": False})
        return httpx.Response(404)


def args(**kw):
    base = dict(url="http://mw", interval=1.0, json=True, test=False, from_start=False, after=None, state_file=None)
    return argparse.Namespace(**(base | kw))


def run_polls(api, a, polls, between=None):
    """Run the poller for *polls* iterations; *between(i)* mutates the fake API between polls."""
    out = io.StringIO()
    client = MiddlewareClient("http://mw", transport=httpx.MockTransport(api))
    calls = {"n": 0}

    def sleep(_):
        calls["n"] += 1
        if between:
            between(calls["n"])

    run(a, client, out, sleep=sleep, max_polls=polls)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def seqs(items):
    return [i["sequence"] for i in items]


def test_default_prints_only_new_events():
    api = FakeAPI(5)
    got = run_polls(api, args(), 3, between=lambda i: api.add(2) if i == 1 else None)
    assert seqs(got) == [6, 7]


def test_from_start_and_after():
    assert seqs(run_polls(FakeAPI(4), args(from_start=True), 1)) == [1, 2, 3, 4]
    assert seqs(run_polls(FakeAPI(4), args(after=2), 1)) == [3, 4]


def test_large_burst_is_fetched_across_pages_without_loss():
    api = FakeAPI(0)
    got = run_polls(api, args(from_start=True), 2, between=lambda i: api.add(1234) if i == 1 else None)
    assert seqs(got) == list(range(1, 1235))


def test_state_file_resumes_without_gaps_or_duplicates(tmp_path):
    state = tmp_path / "last.txt"
    api = FakeAPI(3)
    assert seqs(run_polls(api, args(from_start=True, state_file=str(state)), 1)) == [1, 2, 3]
    assert state.read_text().strip() == "3"
    api.add(2)
    # A new run (e.g. after a restart) resumes from the state file even with --from-start.
    assert seqs(run_polls(api, args(from_start=True, state_file=str(state)), 1)) == [4, 5]
    assert state.read_text().strip() == "5"


def test_survives_middleware_outage(capsys):
    api = FakeAPI(2)

    def between(i):
        if i == 1:
            api.down = True
        elif i == 3:
            api.down = False
            api.add(3)

    got = run_polls(api, args(), 5, between=between)
    assert seqs(got) == [3, 4, 5]
    err = capsys.readouterr().err
    assert err.count("cannot reach middleware") == 1  # reported once per outage
    assert "reconnected to middleware" in err


def test_waits_for_middleware_at_startup(capsys):
    """Default mode must ask the middleware for the newest sequence; it waits until it can."""
    api = FakeAPI(2)
    api.down = True

    def between(i):
        if i == 2:
            api.down = False  # middleware comes up during the start-up wait
        elif i == 3:
            api.add(2)  # new events after the poller started

    got = run_polls(api, args(), 2, between=between)
    assert seqs(got) == [3, 4]  # nothing from before start-up, nothing missed after
    assert capsys.readouterr().err.count("waiting for middleware") == 1


def test_from_start_while_middleware_down_keeps_retrying():
    api = FakeAPI(2)
    api.down = True
    got = run_polls(api, args(from_start=True), 3, between=lambda i: setattr(api, "down", False) if i == 1 else None)
    assert seqs(got) == [1, 2]


def test_bad_api_key_fails_immediately():
    api = FakeAPI(1)
    api.status = 401
    with pytest.raises(ClientError, match="bad key"):
        run_polls(api, args(), 1)


def test_event_log_reset_restarts_from_beginning(capsys):
    api = FakeAPI(10)

    def between(i):
        if i == 1:
            api.events = []  # middleware started with a new, empty database
        elif i == 2:
            api.add(2)

    got = run_polls(api, args(after=10), 4, between=between)
    assert seqs(got) == [1, 2]
    assert "event log restarted" in capsys.readouterr().err


def test_test_reports_mode_and_buffer_restart():
    api = FakeAPI(0)
    api.test_reports = [{"sequence": i, "epc": "A", "antenna": 1, "rssi": -50.0, "timestamp": "t"} for i in (1, 2)]
    api.test_last = 2

    def between(i):
        if i == 1:
            api.test_reports.append({"sequence": 3, "epc": "B", "antenna": 2, "rssi": -45.0, "timestamp": "t"})
            api.test_last = 3
        elif i == 2:  # middleware restarted: sequence numbers start again
            api.test_reports = [{"sequence": 1, "epc": "C", "antenna": 1, "rssi": -60.0, "timestamp": "t"}]
            api.test_last = 1

    got = run_polls(api, args(test=True), 3, between=between)
    assert [r["epc"] for r in got] == ["B", "C"]  # only reads after start; restart handled


def test_human_readable_output():
    api = FakeAPI(1)
    out = io.StringIO()
    run(args(json=False, from_start=True), MiddlewareClient("http://mw", transport=httpx.MockTransport(api)), out,
        sleep=lambda _: None, max_polls=1)
    line = out.getvalue()
    assert line.startswith("#1 ") and "EPC0001" in line and "rssi_quadratic_fit (high)" in line
