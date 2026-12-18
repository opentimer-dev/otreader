"""The race in progress, kept in a small file so a restart can tell recovery from a new race.

``<data_directory>/race_state.json`` holds the race start (if any) and the time of the last
activity: a timing read or a race start.  At start-up, recent activity means OTReader was
interrupted (power failure, crash, quick restart) and the race goes on.  Otherwise, or when the
file is missing or unreadable, a new race is assumed.  Deleting the file while OTReader is
stopped therefore forces a new race.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from app.clock import iso_us

log = logging.getLogger(__name__)

FILENAME = 'race_state.json'


class RaceState:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.last_activity_us: int | None = None
        self.race: dict[str, Any] | None = None  # {'started_at_us': int, 'source': str}
        self._saved: str | None = None

    def load(self) -> bool:
        """Read the file.  Returns False, leaving the state empty, if there is no usable file."""
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            last, race = int(data['last_activity_us']), data['race']
            if race is not None:
                race = {'started_at_us': int(race['started_at_us']), 'source': str(race['source'])}
        except FileNotFoundError:
            return False
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.error('Ignoring unusable %s: %r', self.path, exc)
            return False
        self.last_activity_us, self.race = last, race
        return True

    def save(self) -> None:
        """Write the file if anything changed: atomic and synced, so it survives a power failure."""
        if self.last_activity_us is None:
            return
        text = json.dumps({
            'last_activity': iso_us(self.last_activity_us),  # for people; the numbers are what is read back
            'last_activity_us': self.last_activity_us,
            'race': self.race,
        }, indent=2)
        if text == self._saved:
            return
        tmp = self.path.with_name(self.path.name + '.tmp')
        with tmp.open('w', encoding='utf-8') as fh:
            fh.write(text + '\n')
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        self._saved = text
