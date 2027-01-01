"""Application service container.

Builds and wires every component; tests inject a manual clock, a connection
factory or an HTTP client factory here.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from app.callbacks.dispatcher import CallbackDispatcher
from app.callbacks.url_validation import CallbackURLError, redact_url
from app.clock import Clock, SystemClock, host_clock_status, iso_us
from app.config import AppConfig, OperatingMode
from app.llrp.client import ReaderManager, ReaderStateError
from app.llrp.transport import LLRPConnection
from app.mode_switch import read_mode_switch
from app.models import Observation, ReportPurpose, TimingEvent
from app.persistence.race_state import FILENAME as RACE_STATE_FILENAME
from app.persistence.race_state import RaceState
from app.persistence.read_log import ReadLog
from app.persistence.recovery import prepare_database, recover_state
from app.persistence.repository import Repository
from app.start_button import StartButton
from app.timing.cooldown import CooldownTracker
from app.timing.inventory import Inventory
from app.timing.live_status import LiveStatus
from app.timing.processor import TimingEngine
from app.timing.test_mode import TestReportBuffer

log = logging.getLogger(__name__)

DB_FILENAME = "otreader.db"
RUNTIME_KEY = "runtime_state"
CLOCK_CHECK_SECONDS = 0.5
SNAPSHOT_MAX_AGE_S = 60.0  # write an unchanged snapshot at least this often


class Services:
    def __init__(
        self,
        config: AppConfig,
        *,
        clock: Clock | None = None,
        connection_factory: Any = LLRPConnection,
        http_client_factory: Any = None,
    ) -> None:
        self.config = config
        self.clock = clock or SystemClock()
        self.data_dir = Path(config.application.data_directory)
        self.db_path = self.data_dir / DB_FILENAME
        self.repo = Repository(self.db_path, self.clock.now_us)
        self.cooldown = CooldownTracker(config.timing.cooldown_seconds, self.clock)
        self.inventory = Inventory(self.cooldown, self.clock)
        self.test_buffer = TestReportBuffer(config.test_mode.buffer_size)
        self.live = LiveStatus(self.clock)
        self.dispatcher = CallbackDispatcher(config.callbacks, self.repo, self.clock, http_client_factory)
        self.engine = TimingEngine(
            config.timing, self.inventory, self.clock, self._commit, self._on_committed, self.test_buffer
        )
        self.race_state = RaceState(self.data_dir / RACE_STATE_FILENAME)
        self.race_recovered = False
        self._race_lock = asyncio.Lock()
        app_cfg = config.application
        self.read_log = ReadLog(self.data_dir / 'reads', self.clock, app_cfg.read_log, app_cfg.read_log_min_free_mb)
        self.reader = ReaderManager(
            config, self._handle_reads, clock=self.clock, persist_state=self._persist_reader_state,
            connection_factory=connection_factory,
        )
        self.start_button = StartButton(config.start_button, self._on_start_button)
        self.mode_switch_reader = read_mode_switch  # replaced by tests
        self.runtime: dict[str, Any] = {}
        self.database_report: dict[str, Any] = {}
        self.recovery_report: dict[str, Any] = {}
        self.started_at_us: int | None = None
        self.started = False
        self.host_clock_status = host_clock_status  # replaced by tests
        self.background_start = False  # the API is up before start() has run
        self.waiting_for_clock = False
        self._snapshot_task: asyncio.Task[None] | None = None
        self._last_snapshot_version = -1
        self._last_snapshot_mono = 0.0
        self.snapshot_error: str | None = None

    # ---------------------------------------------------------------- lifecycle

    def needs_clock_wait(self) -> bool:
        """Whether the host clock is known to be wrong still, as on a Raspberry Pi just after boot."""
        return self.config.application.clock_wait_seconds > 0 and self._clock_unsynchronised()

    def _clock_unsynchronised(self) -> bool:
        return self.host_clock_status()['synchronized'] is False  # None: cannot tell, so never wait

    def start_in_background(self) -> asyncio.Task[None]:
        """Start once the host clock is right, so the API and the display are up meanwhile.

        Recovery compares the clock with the last activity: with the stale time a Raspberry Pi boots
        with, every start would look like an interrupted race.  The reader clock is set from it too."""
        self.background_start = self.waiting_for_clock = True
        return asyncio.create_task(self._start_when_clock_ready(), name='start-up')

    async def _start_when_clock_ready(self) -> None:
        limit = self.config.application.clock_wait_seconds
        begin = self.clock.monotonic()
        log.info('Waiting up to %.0f s for the host clock to be synchronised', limit)
        while (unsynchronised := self._clock_unsynchronised()) and self.clock.monotonic() - begin < limit:
            await asyncio.sleep(CLOCK_CHECK_SECONDS)
        waited = self.clock.monotonic() - begin
        if unsynchronised:
            log.warning('Host clock still not synchronised after %.0f s: starting anyway. The reader clock will not be '
                        'set; use "Set reader clock" once the host has a time source', waited)
        else:
            log.info('Host clock synchronised after %.0f s', waited)
        self.waiting_for_clock = False
        await self.start()

    @property
    def startup(self) -> str:
        if self.started:
            return 'ready'
        return 'waiting_for_clock' if self.waiting_for_clock else 'starting'

    async def start(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.database_report = await asyncio.to_thread(prepare_database, self.db_path)
        await self.repo.open()
        self.runtime = await self.repo.get_meta(RUNTIME_KEY, {}) or {}
        self.runtime.pop('race', None)  # kept here by earlier versions
        resuming = await self._resume_or_new_race()
        race = self.race_state.race
        self.recovery_report = await recover_state(
            self.repo, self.inventory, self.config.timing.cooldown_seconds, self.clock.now_us(),
            race['started_at_us'] if race else None,
        ) | {'resumed_race_in_progress': resuming}

        url = self.runtime["callback_url"] if "callback_url" in self.runtime else self.config.callbacks.url
        await self.dispatcher.start(None)
        if url:
            try:
                await self.dispatcher.set_url(url)
            except CallbackURLError as exc:
                log.error("Configured callback URL %s rejected: %s; callbacks disabled", redact_url(url), exc)

        self.read_log.start()
        await self.engine.start()
        self._last_snapshot_version = self.inventory.version
        self._last_snapshot_mono = self.clock.monotonic()
        self._snapshot_task = asyncio.create_task(self._snapshot_loop(), name="inventory-snapshot")
        switch_mode = await asyncio.to_thread(self.mode_switch_reader, self.config.mode_switch)
        await self.reader.start(restored=self.runtime.get("reader"), resume=resuming, mode=switch_mode)
        await self._apply_mode_switch(switch_mode)
        self.start_button.start()
        self.started_at_us = self.clock.now_us()
        self.started = True
        log.info("OTReader started (data directory %s)", self.data_dir.resolve())

    async def _apply_mode_switch(self, switch_mode: OperatingMode | None) -> None:
        """A race starts only in start line mode: if the mode switch now selects another mode,
        the start of an interrupted race is undone, as a mode change from the API would."""
        if switch_mode not in (None, OperatingMode.START_LINE) and self.engine.race_started:
            log.warning('Mode switch selects %s mode: undoing the start of the interrupted race', switch_mode.value)
            self.race_recovered = False
            await self.reset_race('mode switch')

    async def _resume_or_new_race(self) -> bool:
        """Decide from the race state file whether this start continues an interrupted race."""
        state, limit = self.race_state, self.config.application.race_recovery_minutes
        found = await asyncio.to_thread(state.load)
        if found:
            idle_min = (self.clock.now_us() - state.last_activity_us) / 60e6
            if idle_min < limit:  # also when negative: the host clock is behind after a power failure
                self.engine.race_started = self.race_recovered = state.race is not None
                log.warning('Last activity %.1f min ago: resuming where OTReader left off (race %s)', idle_min,
                            f"started at {iso_us(state.race['started_at_us'])}" if state.race else 'not started')
                return True
            log.info('Last activity %.0f min ago: assuming a new race', idle_min)
        else:
            log.info('No usable race state in %s: assuming a new race', state.path)
        if state.race:
            self.read_log.add_marker('race_reset', OperatingMode.START_LINE.value)
            state.race = None
            await self._save_race_state()
        await self.repo.clear_inventory()  # tags and cooldowns of the previous race; events are kept
        return False

    async def _save_race_state(self) -> None:
        # A storage problem must never block the race start or reading.
        try:
            async with self._race_lock:
                await asyncio.to_thread(self.race_state.save)
        except OSError as exc:
            log.error('Cannot save %s: %s', self.race_state.path, exc)

    async def stop(self) -> None:
        log.info("Shutting down...")
        await self.start_button.stop()
        await self.reader.shutdown()  # stop tag ingestion first
        await self.engine.stop()  # finalise open passes, drain commits
        await asyncio.to_thread(self.read_log.stop)
        await self._save_race_state()
        if self._snapshot_task is not None:
            self._snapshot_task.cancel()
            try:
                await self._snapshot_task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.snapshot(force=True)
        except Exception as exc:
            log.error("Final inventory snapshot failed: %s", exc)
        await self.dispatcher.stop()
        await self.repo.close()
        self.started = False
        log.info("Shutdown complete")

    # ---------------------------------------------------------------- wiring

    def _handle_reads(self, observations: list[Observation], purpose: ReportPurpose, mode: OperatingMode | None) -> None:
        # Logged first, so the reads are kept even if processing them fails.
        try:
            self.read_log.add_reads(observations, purpose.value, mode.value if mode else None)
        except Exception:
            log.exception('Could not add reads to the raw read log')
        if purpose == ReportPurpose.TIMING:
            self.race_state.last_activity_us = self.clock.now_us()
        self.engine.handle(observations, purpose, mode)
        self.live.add(observations, purpose)

    async def _commit(self, event: TimingEvent, observations: list[dict[str, Any]], row: dict[str, Any] | None) -> int | None:
        return await self.repo.insert_event(event, observations, row, create_callback=self.dispatcher.enabled)

    def _on_committed(self, event: TimingEvent) -> None:
        self.dispatcher.notify(event.event_id)

    async def _persist_runtime(self) -> None:
        await self.repo.set_meta(RUNTIME_KEY, self.runtime)

    async def _persist_reader_state(self, state: dict[str, Any]) -> None:
        self.runtime["reader"] = state
        await self._persist_runtime()

    # ---------------------------------------------------------------- snapshots

    async def snapshot(self, force: bool = False) -> bool:
        version = self.inventory.version
        age = self.clock.monotonic() - self._last_snapshot_mono
        if not force and version == self._last_snapshot_version and age < SNAPSHOT_MAX_AGE_S:
            return False
        rows = self.inventory.snapshot(self.engine.uncommitted_epcs)  # serialised on the loop, written in order
        await self.repo.save_inventory_snapshot(rows)
        self._last_snapshot_version = version
        self._last_snapshot_mono = self.clock.monotonic()
        return True

    async def _snapshot_loop(self) -> None:
        interval = self.config.application.persistence_interval
        while True:
            await asyncio.sleep(interval)
            await self._save_race_state()
            try:
                await self.snapshot()
                self.snapshot_error = None
            except Exception as exc:
                self.snapshot_error = f"{type(exc).__name__}: {exc}"
                log.error("Inventory snapshot failed: %s", exc)

    # ---------------------------------------------------------------- operations

    async def set_callback_url(self, url: str) -> str:
        validated = await self.dispatcher.set_url(url)
        self.runtime["callback_url"] = validated
        await self._persist_runtime()
        return validated

    async def disable_callbacks(self) -> None:
        self.dispatcher.disable()
        self.runtime["callback_url"] = None
        await self._persist_runtime()

    def race_status(self) -> dict[str, Any]:
        race = self.race_state.race or {}
        started = self.engine.race_started
        return {
            'started': started,
            'started_at': iso_us(race.get('started_at_us')),
            'source': race.get('source'),
            'recovered': started and self.race_recovered,
            'start_line_timing': 'first_read' if started else 'last_read',
        }

    async def start_race(self, source: str = 'api') -> dict[str, Any]:
        """The race start trigger.  Every trigger (web page, API, display, start button) calls this.

        Takes effect at once; a second trigger changes nothing."""
        if self.engine.race_started:
            return self.race_status() | {'changed': False}
        if self.reader.mode != OperatingMode.START_LINE:
            raise ReaderStateError('the race can only be started in start_line mode')
        now = self.clock.now_us()
        self.engine.start_race()
        self.read_log.add_marker('race_start', self.reader.mode.value)
        self.race_recovered = False
        self.race_state.race = {'started_at_us': now, 'source': source}
        self.race_state.last_activity_us = now
        log.info('Race started (%s) at %s', source, iso_us(now))
        await self._persist_race()
        return self.race_status() | {'changed': True}

    def _on_start_button(self, sent_at: str | None = None) -> None:
        pressed = f'Start button pressed (at {sent_at})' if sent_at else 'Start button pressed'
        if self.engine.race_started:
            log.info('%s: the race has already started', pressed)
        elif self.reader.mode != OperatingMode.START_LINE:
            log.warning('%s in %s mode: ignored (it starts the race only in start_line mode)',
                        pressed, self.reader.mode.value)
        else:
            log.info(pressed)
            asyncio.get_running_loop().create_task(self._start_race_from_button(), name='start-button-race-start')

    async def _start_race_from_button(self) -> None:
        try:
            await self.start_race('gpio')
        except Exception:
            log.exception('Starting the race from the start button failed')

    async def reset_race(self, reason: str = 'api') -> dict[str, Any]:
        """Undo the race start: back to last-read timing without cooldown."""
        changed = self.engine.race_started
        self.engine.reset_race()
        self.race_state.race = None
        if changed:
            self.read_log.add_marker('race_reset', self.reader.mode.value)
            log.info('Race start reset (%s)', reason)
            await self._persist_race()
        return self.race_status() | {'changed': changed}

    async def _persist_race(self) -> None:
        await self._save_race_state()
        try:
            await self.snapshot(force=True)  # so a crash cannot bring back cleared cooldowns
        except Exception:
            log.exception('Inventory snapshot after a race state change failed')

    async def set_mode(self, mode: OperatingMode) -> dict[str, Any]:
        result = await self.reader.set_mode(mode)
        if result['changed']:
            await self.reset_race('mode change')  # the next start needs its own trigger
        return result

    async def remove_tag(self, epc: str) -> bool:
        existed = self.engine.remove_tag(epc)
        await self.repo.remove_inventory_tag(epc)
        return existed

    async def clear_inventory(self) -> int:
        n = self.engine.clear()
        await self.repo.clear_inventory()
        return n

    # ---------------------------------------------------------------- health

    def persistence_status(self) -> dict[str, Any]:
        h = self.repo.health()
        return {
            "healthy": h["healthy"] and self.snapshot_error is None and self.engine.last_commit_error is None,
            "database": h["path"],
            "size_bytes": h["size_bytes"],
            "last_successful_write": iso_us(h["last_write_us"]),
            "last_inventory_snapshot": iso_us(h["last_snapshot_us"]),
            "snapshot_interval_seconds": self.config.application.persistence_interval,
            "last_error": h["last_error"] or self.snapshot_error or self.engine.last_commit_error,
            "write_failures": h["write_failures"],
            "uncommitted_events": self.engine.stats()["uncommitted_events"],
            'read_log': self.read_log.status(),
            "startup_database_check": self.database_report,
            "startup_recovery": self.recovery_report,
        }

    def readiness(self) -> tuple[bool, list[str]]:
        reasons = []
        if not self.started:
            reasons.append("application is starting")
        if not self.persistence_status()["healthy"]:
            reasons.append("persistence is failing")
        if not self.reader.connected:
            reasons.append(f"reader not connected (state: {self.reader.state.value})")
        return not reasons, reasons
