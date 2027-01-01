"""What the status bar shows about the Pi itself: network mode, Wi-Fi and clock sync.

All of it is read from the local system, so it is shown even while OTReader is
not responding.  Every reader returns None for "unknown" rather than raising.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

NETWORK_MODES = ('standalone', 'network')


@dataclass(frozen=True)
class Wifi:
    connected: bool
    dbm: int | None = None  # signal level while connected

    @property
    def bars(self) -> int:
        """0 (not connected) to 3."""
        if not self.connected:
            return 0
        if self.dbm is None or self.dbm >= -60:
            return 3
        return 2 if self.dbm >= -70 else 1


@dataclass(frozen=True)
class HostStatus:
    network_mode: str | None = None  # standalone, network, or None if unknown
    wifi: Wifi | None = None  # None: no Wi-Fi interface
    clock_synced: bool | None = None  # NTP; None if it cannot be told


def read_network_mode(path: str | None) -> str | None:
    """The mode another program leaves at ``path``: a directory in which it creates a file named
    standalone or networked (/run/boot-mode), or a file holding the word (any case, any whitespace)."""
    if not path:
        return None
    if Path(path).is_dir():
        if Path(path, 'standalone').exists():
            return 'standalone'
        return 'network' if Path(path, 'networked').exists() else None
    try:
        word = Path(path).read_text(errors='replace').strip().lower()
    except OSError:
        return None
    if word == 'networked':
        return 'network'
    return word if word in NETWORK_MODES else None


def read_wifi(interface: str, sys_net: str = '/sys/class/net', proc_wireless: str = '/proc/net/wireless') -> Wifi | None:
    """Whether ``interface`` is associated with a Wi-Fi network, and its signal level."""
    try:
        state = Path(sys_net, interface, 'operstate').read_text().strip()
    except OSError:
        return None  # no such interface
    if state != 'up':  # a Wi-Fi interface is up only while associated
        return Wifi(False)
    dbm = None
    try:
        for line in Path(proc_wireless).read_text().splitlines()[2:]:
            name, _, values = line.partition(':')
            if name.strip() == interface:
                level = float(values.split()[2].rstrip('.'))
                dbm = int(level) if -120 < level < 0 else None
    except (OSError, ValueError, IndexError):
        pass
    return Wifi(True, dbm)


def read_clock_synced() -> bool | None:
    from app.clock import host_clock_status

    return host_clock_status()['synchronized']


def host_reader(network_mode_file: str | None, wifi_interface: str,
                clock_synced: Callable[[], bool | None] = read_clock_synced) -> Callable[[], HostStatus]:
    def read() -> HostStatus:
        return HostStatus(read_network_mode(network_mode_file), read_wifi(wifi_interface), clock_synced())
    return read
