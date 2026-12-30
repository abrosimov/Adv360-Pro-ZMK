import argparse
import os
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from adv360_flash.commands import run_command
from adv360_flash.drive import DriveWatcher
from adv360_flash.firmware import FirmwareSelectionError, HalfChoice, resolve_plan
from adv360_flash.flasher import Flasher
from adv360_flash.keymap import GitKeymapHistory, find_repository_root
from adv360_flash.record import renders_root, state_file_path
from adv360_flash.render import KeymapRenderer

FIRMWARE_DIR_IN_REPO: Final = Path("firmware")
PHYSICAL_LAYOUT_IN_REPO: Final = Path("config/boards/arm/adv360/adv360-layouts.dtsi")
DEFAULT_DRIVE_TIMEOUT_S: Final = 120.0


@dataclass(frozen=True)
class Options:
    source: Path
    half: HalfChoice | None
    drive_timeout: float


def parse_half_choice(value: str | None) -> HalfChoice | None:
    match value:
        case None:
            return None
        case "left" | "right" | "both":
            return value
        case _:
            raise ValueError(f"unknown half {value!r}")


def parse_options(argv: Sequence[str] | None, repo: Path) -> Options:
    parser = argparse.ArgumentParser(
        description="Copy Advantage360 Pro firmware to a half in bootloader mode and record the flashed keymap."
    )
    parser.add_argument(
        "source",
        nargs="?",
        type=Path,
        default=repo / FIRMWARE_DIR_IN_REPO,
        help="a .uf2 file, a directory (newest build is used) or a CI artifact .zip; default: firmware/",
    )
    parser.add_argument(
        "--half",
        choices=("left", "right", "both"),
        help="which half to flash; default: both (left first), or the half a single .uf2 is for",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_DRIVE_TIMEOUT_S,
        help="seconds to wait for each bootloader drive (default: %(default).0f)",
    )
    args = parser.parse_args(argv)
    source: Path = args.source
    half: str | None = args.half
    timeout: float = args.timeout
    if timeout <= 0:
        parser.error("--timeout must be positive")
    return Options(source=source.expanduser(), half=parse_half_choice(half), drive_timeout=timeout)


def main(argv: Sequence[str] | None = None) -> int:
    repo = find_repository_root(Path.cwd(), run_command)
    options = parse_options(argv, repo)
    with tempfile.TemporaryDirectory(prefix="adv360-flash-") as workdir:
        try:
            plan = resolve_plan(options.source, options.half, Path(workdir))
        except FirmwareSelectionError as err:
            print(f"error: {err}", file=sys.stderr)
            return 2
        flasher = Flasher(
            watcher=DriveWatcher(),
            history=GitKeymapHistory(repo, run_command),
            renderer=KeymapRenderer(run_command, repo / PHYSICAL_LAYOUT_IN_REPO),
            renders=renders_root(os.environ, Path.home()),
            state_file=state_file_path(os.environ, Path.home()),
            now=lambda: datetime.now(UTC),
            out=sys.stdout,
        )
        try:
            return flasher.flash(plan, options.drive_timeout)
        except KeyboardInterrupt:
            print("\naborted", file=sys.stderr)
            return 130
