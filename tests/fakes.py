import os
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

import pytest

from adv360_flash.commands import CommandError, CommandResult
from adv360_flash.drive import DriveWatcher
from adv360_flash.firmware import Firmware, parse_firmware_name
from adv360_flash.keymap import KeymapLookupError
from adv360_flash.render import Layer

SHA = "1a2b3c4"
OLDER = "202601010900"
NEWER = "202601020900"
FLASHED_AT = datetime(2026, 3, 4, 2, 6, 7, tzinfo=timezone(timedelta(hours=4)))
FLASHED_AT_UTC = "2026-03-03T22:06:07Z"
KEYMAP_TEXT = '/ { keymap { compatible = "zmk,keymap"; }; };\n'

# The shape keymap-drawer 0.23.0 emits for layers holding at least one non-plain key.
DRAWER_YAML = """\
layout: {zmk_keyboard: adv360}
layers:
  Base:
  - '='
  - '1'
  - {t: DEL, h: Nav}
  Num Pad / F:
  - F1
  - {type: held}
  'on':
  - {t: ▽, type: trans}
combos:
- p: [63, 64]
  k: Swap
"""
EXPECTED_LAYERS = (
    Layer(0, "Base", "00-Base.svg"),
    Layer(1, "Num Pad / F", "01-Num_Pad_F.svg"),
    Layer(2, "on", "02-on.svg"),
)


class Build(NamedTuple):
    left: Path
    right: Path


def ok(stdout: str = "") -> CommandResult:
    return CommandResult(0, stdout, "")


def failed(stderr: str = "") -> CommandResult:
    return CommandResult(1, "", stderr)


def touch(path: Path, data: bytes = b"uf2") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def firmware_at(path: Path) -> Firmware:
    firmware = parse_firmware_name(path)
    assert firmware is not None
    return firmware


def names(plan: Sequence[Firmware]) -> list[str]:
    return [firmware.path.name for firmware in plan]


def refuse_fsync_once(monkeypatch: pytest.MonkeyPatch) -> None:
    real_fsync = os.fsync
    failures = [OSError("input/output error")]

    def fsync(descriptor: int) -> None:
        if failures:
            raise failures.pop()
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)


class ScriptedRunner:
    def __init__(self, replies: Sequence[CommandResult | CommandError]) -> None:
        self.__replies = list(replies)
        self.calls: list[tuple[str, ...]] = []
        self.timeouts: list[float] = []

    def __call__(self, args: Sequence[str], *, timeout: float) -> CommandResult:
        self.calls.append(tuple(args))
        self.timeouts.append(timeout)
        assert timeout > 0
        reply = self.__replies.pop(0)
        if isinstance(reply, CommandError):
            raise reply
        return reply


class FakeKeymapDrawer:
    def __init__(
        self,
        yaml_text: str | bytes = DRAWER_YAML,
        *,
        failing: str | None = None,
        silent: str | None = None,
        raises: BaseException | None = None,
    ) -> None:
        self.__yaml_text = yaml_text
        self.__failing = failing
        self.__silent = silent
        self.__raises = raises
        self.calls: list[tuple[str, ...]] = []
        self.parsed_sources: list[str] = []

    def __call__(self, args: Sequence[str], *, timeout: float) -> CommandResult:
        self.calls.append(tuple(args))
        assert timeout > 0
        if self.__raises is not None:
            raise self.__raises
        subcommand = args[args.index("keymap") + 1]
        if subcommand == self.__failing:
            return failed("Traceback\nValueError: bad keymap\n\n")
        if subcommand == self.__silent:
            return ok()
        output = Path(args[args.index("-o") + 1])
        if subcommand == "parse":
            source = Path(args[args.index("-z") + 1])
            self.parsed_sources.append(source.read_text(encoding="utf-8"))
            match self.__yaml_text:
                case str(text):
                    output.write_text(text, encoding="utf-8")
                case bytes(data):
                    output.write_bytes(data)
        else:
            output.write_text(f"<svg>{args[args.index('-s') + 1]}</svg>", encoding="utf-8")
        return ok()


class FakeHistory:
    def __init__(self, text: str | None = None) -> None:
        self.__text = text
        self.asked: list[str] = []

    def keymap_at(self, sha: str) -> str:
        self.asked.append(sha)
        if self.__text is None:
            raise KeymapLookupError("git fetch origin failed: offline")
        return self.__text


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeBootloader:
    """A half's UF2 drive: it mounts while the script waits and reboots once it holds an image."""

    def __init__(
        self,
        root: Path,
        *,
        connects: bool = True,
        reboots: bool = True,
        drives: Sequence[str] = ("ADV360PRO",),
        already_mounted: Sequence[str] = (),
    ) -> None:
        self.__clock = FakeClock()
        self.__connects = connects
        self.__reboots = reboots
        self.__drives = tuple(root / name for name in drives)
        self.__already_mounted = frozenset(root / name for name in already_mounted)
        for drive in self.__drives:
            drive.mkdir(parents=True)
        self.__plugged = False
        self.received: list[tuple[str, bytes]] = []

    def list_volumes(self) -> frozenset[Path]:
        if self.__plugged and self.__reboots:
            images = [image for drive in self.__drives for image in drive.glob("*.uf2")]
            for image in images:
                self.received.append((image.name, image.read_bytes()))
                image.unlink()
                self.__plugged = False
        present = frozenset(self.__drives) if self.__plugged else frozenset[Path]()
        return present | self.__already_mounted

    def sleep(self, seconds: float) -> None:
        self.__clock.sleep(seconds)
        self.__plugged = self.__connects

    def watcher(self) -> DriveWatcher:
        return DriveWatcher(
            self.list_volumes, self.__clock.monotonic, self.sleep, poll_interval=1.0
        )
