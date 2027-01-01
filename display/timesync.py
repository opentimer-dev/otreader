"""Update this device's clock from NTP now, through chrony.

    python -m display.timesync

Run as root by otreader-timesync.service, which the display's System screen starts.  Asks the time
servers for fresh measurements, waits for chrony to use one, then steps the clock by whatever
offset is left.  Exit status: 0 updated, 3 no time server answered, 1 chrony failed.
"""

from __future__ import annotations

import subprocess
import sys
import time

from display.system import NO_ANSWER, read_ntp_time

WAIT_SECONDS = 20.0
CHECK_SECONDS = 0.5


def chronyc(*args: str) -> None:
    subprocess.run(['chronyc', *args], check=True, timeout=10)


def main() -> int:
    before = read_ntp_time()
    try:
        chronyc('burst', '2/4')
        deadline = time.monotonic() + WAIT_SECONDS
        while (updated := read_ntp_time()) is None or updated == before:
            if time.monotonic() >= deadline:
                print('No time server answered', file=sys.stderr)
                return NO_ANSWER
            time.sleep(CHECK_SECONDS)
        chronyc('makestep')
    except (OSError, subprocess.SubprocessError) as exc:
        print(f'chronyc failed: {exc}', file=sys.stderr)
        return 1
    print('Clock updated from NTP')
    return 0


if __name__ == '__main__':
    sys.exit(main())
