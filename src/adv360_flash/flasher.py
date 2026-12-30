import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, TextIO

from adv360_flash.drive import DriveTimeoutError, DriveWatcher, FlashError, copy_firmware
from adv360_flash.firmware import Firmware, Half
from adv360_flash.keymap import Keymap, KeymapHistory, Skipped, resolve_keymap
from adv360_flash.record import (
    build_state,
    build_unknown_state,
    promote_renders,
    stage_renders_dir,
    write_state,
)
from adv360_flash.render import KeymapRenderer, Layer, RenderError

DRIVE_GONE_TIMEOUT_S: Final = 30.0
COPY_VANISH_GRACE_S: Final = 5.0
BOOTLOADER_PROMPTS: Final[Mapping[Half, str]] = {
    "left": "Connect the left half by USB and press Mod+macro1 (or its reset button).",
    "right": "Connect the right half by USB and press Mod+macro3 (or its reset button).",
}
POWER_CYCLE_HINT: Final = "Switch both halves off, then switch the left half back on."


@dataclass(frozen=True)
class PreparedRecord:
    keymap: Keymap
    staging: Path
    layers: tuple[Layer, ...]


class Flasher:
    def __init__(
        self,
        watcher: DriveWatcher,
        history: KeymapHistory,
        renderer: KeymapRenderer,
        renders: Path,
        state_file: Path,
        now: Callable[[], datetime],
        out: TextIO,
    ) -> None:
        self.__watcher = watcher
        self.__history = history
        self.__renderer = renderer
        self.__renders = renders
        self.__state_file = state_file
        self.__now = now
        self.__out = out

    def flash(self, plan: Sequence[Firmware], drive_timeout: float) -> int:
        status = 0
        for position, firmware in enumerate(plan):
            prepared = self.__prepare(firmware) if firmware.half == "left" else None
            try:
                volume = self.__copy(firmware, drive_timeout, power_cycle=position > 0)
                if isinstance(prepared, PreparedRecord):
                    status |= self.__record(firmware, prepared)
            except (DriveTimeoutError, FlashError) as err:
                self.__say(f"error: {err}")
                return 1
            finally:
                if isinstance(prepared, PreparedRecord):
                    shutil.rmtree(prepared.staging, ignore_errors=True)
            if isinstance(prepared, Skipped):
                status |= self.__forget(firmware, prepared)
            if not self.__watcher.wait_until_gone(volume, DRIVE_GONE_TIMEOUT_S):
                self.__say(
                    f"warning: {volume} is still mounted; the bootloader may not have taken the image"
                )
        return status

    def __prepare(self, firmware: Firmware) -> PreparedRecord | Skipped:
        keymap = resolve_keymap(firmware, self.__history)
        if isinstance(keymap, Skipped):
            return keymap
        self.__say(
            f"Rendering the keymap of {keymap.sha} (source: {keymap.origin}) with keymap-drawer…"
        )
        try:
            staging = stage_renders_dir(self.__renders, keymap.sha)
        except OSError as err:
            return Skipped(f"cannot create {self.__renders}: {err}")
        try:
            layers = self.__renderer.render(keymap.text, staging)
        except (RenderError, OSError) as err:
            shutil.rmtree(staging, ignore_errors=True)
            return Skipped(f"rendering failed: {err}")
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return PreparedRecord(keymap, staging, layers)

    def __copy(self, firmware: Firmware, drive_timeout: float, *, power_cycle: bool) -> Path:
        baseline = self.__watcher.current()
        if baseline:
            mounted = ", ".join(str(volume) for volume in sorted(baseline))
            self.__say(f"Ignoring UF2 drives that were already mounted: {mounted}.")
        if power_cycle:
            self.__say(POWER_CYCLE_HINT)
        self.__say(
            f"{BOOTLOADER_PROMPTS[firmware.half]} Waiting up to {drive_timeout:.0f} s for its bootloader drive…"
        )
        volume = self.__watcher.wait_for_new(baseline, drive_timeout)
        self.__say(f"Copying {firmware.path.name} to {volume}…")
        copy_firmware(
            firmware.path,
            volume,
            lambda drive: self.__watcher.wait_until_gone(drive, COPY_VANISH_GRACE_S),
        )
        self.__say(f"Flashed the {firmware.half} half.")
        return volume

    def __record(self, firmware: Firmware, prepared: PreparedRecord) -> int:
        try:
            renders = promote_renders(prepared.staging, self.__renders, prepared.keymap.sha)
            write_state(
                self.__state_file,
                build_state(firmware, prepared.keymap, renders, prepared.layers, self.__now()),
            )
        except OSError as err:
            self.__say(f"warning: flashed, but recording the keymap failed: {err}")
            self.__mark_unknown(firmware, f"recording the keymap failed: {err}")
            return 1
        self.__say(
            f"Recorded keymap {prepared.keymap.sha} in {self.__state_file}; renders in {renders}."
        )
        return 0

    def __forget(self, firmware: Firmware, skipped: Skipped) -> int:
        self.__say(f"The flashed keymap was not recorded: {skipped.reason}.")
        return self.__mark_unknown(firmware, skipped.reason)

    def __mark_unknown(self, firmware: Firmware, reason: str) -> int:
        if not self.__state_file.exists():
            return 0
        try:
            write_state(self.__state_file, build_unknown_state(firmware, reason, self.__now()))
        except OSError as err:
            self.__say(
                f"warning: {self.__state_file} still names the previous keymap; "
                f"marking it unknown failed: {err}"
            )
            return 1
        self.__say(f"Marked the keymap in {self.__state_file} as unknown.")
        return 0

    def __say(self, message: str) -> None:
        print(message, file=self.__out, flush=True)
