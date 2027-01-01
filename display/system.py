"""What the System screen shows about the Pi: hardware, NTP updates and the Wi-Fi network.

Like ``host.py`` it reads only the local system, and unknown values are None.  Reading it runs
``chronyc``, so the display does it in a thread, and only while the System screen is shown.
"""

from __future__ import annotations

import array
import asyncio
import fcntl
import os
import re
import socket
import struct
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from display.host import Wifi, read_wifi

TIMESYNC_UNIT = 'otreader-timesync.service'
TIMESYNC_TIMEOUT = 60.0
NO_ANSWER = 3  # exit status of display.timesync when no time server answered

SIOCGIWESSID = 0x8B1B
LOCAL_REFID = '7F7F0101'  # chrony's "local" reference: its own clock, not NTP


class TimeSyncError(Exception):
    """A forced clock update failed; the message is shown on the display."""


@dataclass(frozen=True)
class SystemInfo:
    model: str | None = None
    cores: int | None = None
    memory_gb: float | None = None
    ntp_time: float | None = None  # Unix time of the last NTP update; None: none yet, or unknown
    wifi_interface: str | None = None  # None: no Wi-Fi interface
    wifi: Wifi | None = None
    ssid: str | None = None


def read_model(device_tree: str = '/proc/device-tree/model', cpuinfo: str = '/proc/cpuinfo') -> str | None:
    """The board, e.g. 'Raspberry Pi 5 Model B' (without the revision)."""
    model = ''
    try:
        model = Path(device_tree).read_text(errors='replace').strip('\0 \n')
    except OSError:
        pass
    if not model:
        try:
            found = re.search(r'^Model\s*:\s*(.+)$', Path(cpuinfo).read_text(errors='replace'), re.MULTILINE)
        except OSError:
            found = None
        model = found.group(1).strip() if found else ''
    return re.sub(r'\s+Rev\s+\S+$', '', model) or None


def read_memory_gb(installed: bool, meminfo: str = '/proc/meminfo') -> float | None:
    """Memory in GB.  The kernel reports a little less than is fitted; with ``installed`` the value is
    rounded up to the size a Raspberry Pi is sold with (a power of two)."""
    try:
        found = re.search(r'^MemTotal:\s*(\d+) kB', Path(meminfo).read_text(), re.MULTILINE)
    except OSError:
        return None
    if not found:
        return None
    gb = int(found.group(1)) / 1024 ** 2
    if not installed:
        return round(gb, 1)
    size = 0.5
    while size < gb:
        size *= 2
    return size


def parse_tracking(output: str) -> float | None:
    """The time of the last NTP update from ``chronyc -c tracking``; None if there has been none."""
    fields = output.strip().split(',')
    try:
        refid, ref_time = fields[0], float(fields[3])
    except (IndexError, ValueError):
        return None
    return ref_time if ref_time > 0 and refid.upper() != LOCAL_REFID else None


def read_ntp_time() -> float | None:
    """Needs no privileges: chronyd answers status queries from any local user."""
    try:
        r = subprocess.run(['chronyc', '-n', '-c', 'tracking'], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_tracking(r.stdout) if r.returncode == 0 else None


def wifi_interfaces(preferred: str, sys_net: str = '/sys/class/net') -> list[str]:
    """Every Wi-Fi interface, the configured one first (a Pi may also have a USB adapter)."""
    found = sorted(p.parent.name for p in Path(sys_net).glob('*/phy80211'))
    return [preferred] + [name for name in found if name != preferred]


def read_ssid(interface: str) -> str | None:
    """The network ``interface`` is associated with (the SIOCGIWESSID ioctl, as ``iwgetid`` uses)."""
    buf = array.array('B', bytes(33))
    address, size = buf.buffer_info()
    request = bytearray(struct.pack('16sPHH', interface.encode()[:15], address, size, 0).ljust(32, b'\0'))
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            fcntl.ioctl(sock.fileno(), SIOCGIWESSID, request)
    except OSError:
        return None
    length = struct.unpack_from('16sPHH', request)[2]
    return buf.tobytes()[:min(length, 32)].rstrip(b'\0').decode(errors='replace') or None


def read_wifi_network(preferred: str, wifi: Callable[[str], Wifi | None] = read_wifi,
                      ssid: Callable[[str], str | None] = read_ssid,
                      interfaces: Callable[[str], list[str]] = wifi_interfaces,
                      ) -> tuple[str | None, Wifi | None, str | None]:
    """(interface, state, SSID) of the first connected Wi-Fi interface, else of the first one there is."""
    states = [(name, w) for name in interfaces(preferred) if (w := wifi(name)) is not None]
    for name, w in states:
        if w.connected:
            return name, w, ssid(name)
    return (*states[0], None) if states else (None, None, None)


def system_reader(wifi_interface: str) -> Callable[[], SystemInfo]:
    model = read_model()
    cores = os.cpu_count()
    memory = read_memory_gb(installed=bool(model and model.startswith('Raspberry Pi')))

    def read() -> SystemInfo:
        return SystemInfo(model, cores, memory, read_ntp_time(), *read_wifi_network(wifi_interface))
    return read


async def _systemctl(*args: str) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            'systemctl', '--no-ask-password', *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as exc:
        raise TimeSyncError(f'Cannot run systemctl: {exc.strerror}') from None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMESYNC_TIMEOUT)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeSyncError('The clock update timed out') from None
    return proc.returncode or 0, out.decode(errors='replace').strip(), err.decode(errors='replace').strip()


async def force_time_sync() -> None:
    """Update the clock from NTP now.

    Setting the clock needs root, which the display does not have: it starts a oneshot unit that
    does (``display/timesync.py``), which a polkit rule lets the otreader user do."""
    code, _, err = await _systemctl('start', TIMESYNC_UNIT)
    if code == 0:
        return
    if not err.startswith('Job for'):  # the unit never ran: not installed, or not allowed
        raise TimeSyncError(err.splitlines()[0] if err else f'systemctl failed ({code})')
    _, status, _ = await _systemctl('show', '-p', 'ExecMainStatus', '--value', TIMESYNC_UNIT)
    raise TimeSyncError('Clock not updated: no time server answered' if status == str(NO_ANSWER)
                        else 'Clock update failed: see the otreader-timesync log')
