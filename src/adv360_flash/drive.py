import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

VOLUMES_ROOT: Final = Path("/Volumes")
UF2_INFO_FILE: Final = "INFO_UF2.TXT"
DRIVE_POLL_INTERVAL_S: Final = 0.5


class DriveTimeoutError(Exception):
    pass


class FlashError(Exception):
    pass


def list_uf2_volumes(root: Path = VOLUMES_ROOT) -> frozenset[Path]:
    try:
        entries = list(root.iterdir())
    except OSError:
        return frozenset()
    found: set[Path] = set()
    for entry in entries:
        try:
            if (entry / UF2_INFO_FILE).is_file():
                found.add(entry)
        except OSError:
            continue
    return frozenset(found)


class DriveWatcher:
    def __init__(
        self,
        list_volumes: Callable[[], frozenset[Path]] = list_uf2_volumes,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        poll_interval: float = DRIVE_POLL_INTERVAL_S,
    ) -> None:
        self.__list_volumes = list_volumes
        self.__monotonic = monotonic
        self.__sleep = sleep
        self.__poll_interval = poll_interval

    def current(self) -> frozenset[Path]:
        return self.__list_volumes()

    def wait_for_new(self, baseline: frozenset[Path], timeout: float) -> Path:
        known = set(baseline)
        deadline = self.__monotonic() + timeout
        while True:
            present = self.__list_volumes()
            new = sorted(present - known)
            if len(new) == 1:
                return new[0]
            if len(new) > 1:
                raise FlashError(
                    f"several bootloader drives appeared at once: {', '.join(map(str, new))}"
                )
            # A drive that went away and comes back is a new bootloader session.
            known &= present
            if self.__monotonic() >= deadline:
                raise DriveTimeoutError(f"no bootloader drive appeared within {timeout:.0f} s")
            self.__sleep(self.__poll_interval)

    def wait_until_gone(self, volume: Path, timeout: float) -> bool:
        deadline = self.__monotonic() + timeout
        while volume in self.__list_volumes():
            if self.__monotonic() >= deadline:
                return False
            self.__sleep(self.__poll_interval)
        return True


def copy_firmware(firmware: Path, volume: Path, drive_gone: Callable[[Path], bool]) -> None:
    try:
        data = firmware.read_bytes()
    except OSError as err:
        raise FlashError(f"cannot read {firmware}: {err}") from err
    written = False
    try:
        with (volume / firmware.name).open("wb", buffering=0) as out:
            view = memoryview(data)
            while view:
                view = view[out.write(view) :]
            written = True
            os.fsync(out.fileno())
    except OSError as err:
        # The bootloader restarts once it holds the whole image, so the drive may vanish mid-sync.
        if written and drive_gone(volume):
            return
        raise FlashError(f"copying {firmware.name} to {volume} failed: {err}") from err
