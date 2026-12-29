import lzma
import re
import sys
import zipfile
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

if sys.version_info >= (3, 14):
    from compression.zstd import ZstdError

    DECOMPRESSION_ERRORS: Final[tuple[type[Exception], ...]] = (
        zlib.error,
        lzma.LZMAError,
        ZstdError,
    )
else:
    DECOMPRESSION_ERRORS: Final[tuple[type[Exception], ...]] = (zlib.error, lzma.LZMAError)

type Half = Literal["left", "right"]
type HalfChoice = Literal["left", "right", "both"]

NO_COMMIT: Final = "xxxxxx"
MAX_ZIP_MEMBER_BYTES: Final = 16 * 1024 * 1024
FIRMWARE_NAME: Final = re.compile(
    r"(?P<timestamp>\d{12})-(?P<commit>[0-9a-f]{4,40}|x{6})-(?P<half>left|right)(?P<clique>-clique)?\.uf2"
)


class FirmwareSelectionError(Exception):
    pass


@dataclass(frozen=True)
class Firmware:
    path: Path
    timestamp: str
    commit: str
    half: Half
    clique: bool

    @property
    def sha(self) -> str | None:
        return None if self.commit == NO_COMMIT else self.commit

    @property
    def prefix(self) -> str:
        return f"{self.timestamp}-{self.commit}"

    @property
    def snapshot_path(self) -> Path:
        return self.path.with_name(f"{self.prefix}.keymap")


def parse_firmware_name(path: Path) -> Firmware | None:
    match = FIRMWARE_NAME.fullmatch(path.name)
    if match is None:
        return None
    half: Half = "left" if match["half"] == "left" else "right"
    return Firmware(
        path=path,
        timestamp=match["timestamp"],
        commit=match["commit"],
        half=half,
        clique=match["clique"] is not None,
    )


def halves_for(choice: HalfChoice) -> tuple[Half, ...]:
    match choice:
        case "left":
            return ("left",)
        case "right":
            return ("right",)
        case "both":
            return ("left", "right")


def select_from_directory(paths: Iterable[Path], halves: Sequence[Half]) -> tuple[Firmware, ...]:
    builds: dict[tuple[str, str, bool], dict[Half, Firmware]] = {}
    for path in paths:
        firmware = parse_firmware_name(path)
        if firmware is None or firmware.half not in halves:
            continue
        key = (firmware.timestamp, firmware.commit, firmware.clique)
        builds.setdefault(key, {})[firmware.half] = firmware
    if not builds:
        raise FirmwareSelectionError(
            f"no {' and '.join(halves)} firmware (<timestamp>-<commit>-<half>.uf2) found"
        )
    newest_timestamp = max(key[0] for key in builds)
    newest = sorted(key for key in builds if key[0] == newest_timestamp)
    if len(newest) > 1:
        names = ", ".join(firmware.path.name for key in newest for firmware in builds[key].values())
        raise FirmwareSelectionError(
            f"several builds share the newest timestamp {newest_timestamp} ({names}); pass one file"
        )
    build = builds[newest[0]]
    missing = [half for half in halves if half not in build]
    if missing:
        prefix = next(iter(build.values())).prefix
        raise FirmwareSelectionError(
            f"the newest build {prefix} has no {' or '.join(missing)} half; "
            f"choose the half with HALF= / --half, or build both halves"
        )
    return tuple(build[half] for half in halves)


def select_single_file(path: Path, choice: HalfChoice | None) -> tuple[Firmware, ...]:
    firmware = parse_firmware_name(path)
    if firmware is None:
        raise FirmwareSelectionError(
            f"{path.name} is not named <timestamp>-<commit>-<left|right>[-clique].uf2, "
            "so its half is unknown"
        )
    if choice is not None and choice != firmware.half:
        raise FirmwareSelectionError(f"{path.name} is {firmware.half} half firmware, not {choice}")
    return (firmware,)


def firmware_members(
    archive: Path, members: Iterable[zipfile.ZipInfo]
) -> tuple[zipfile.ZipInfo, ...]:
    # Members land flat, and APFS is case-insensitive, so names are compared casefolded.
    chosen: dict[str, zipfile.ZipInfo] = {}
    for member in members:
        name = Path(member.filename).name
        if member.is_dir() or not name.endswith((".uf2", ".keymap")):
            continue
        if member.file_size > MAX_ZIP_MEMBER_BYTES:
            raise FirmwareSelectionError(f"{member.filename} in {archive.name} is too large")
        earlier = chosen.get(name.casefold())
        if earlier is not None:
            raise FirmwareSelectionError(
                f"{archive.name} holds several members named {name} "
                f"({earlier.filename}, {member.filename}); unpack it and pass one file"
            )
        chosen[name.casefold()] = member
    return tuple(chosen.values())


def extract_firmware_zip(archive: Path, destination: Path) -> Path:
    try:
        with zipfile.ZipFile(archive) as bundle:
            for member in firmware_members(archive, bundle.infolist()):
                (destination / Path(member.filename).name).write_bytes(bundle.read(member))
    # RuntimeError covers encrypted members and NotImplementedError (unsupported compression).
    except (zipfile.BadZipFile, *DECOMPRESSION_ERRORS, EOFError, RuntimeError, OSError) as err:
        raise FirmwareSelectionError(f"cannot read {archive}: {err}") from err
    return destination


def resolve_plan(source: Path, choice: HalfChoice | None, workdir: Path) -> tuple[Firmware, ...]:
    if source.is_dir():
        directory = source
    elif not source.is_file():
        raise FirmwareSelectionError(f"{source} does not exist")
    else:
        match source.suffix.lower():
            case ".uf2":
                return select_single_file(source, choice)
            case ".zip":
                directory = extract_firmware_zip(source, workdir)
            case _:
                raise FirmwareSelectionError(
                    f"{source.name} is neither a .uf2 file, a directory nor a .zip"
                )
    return select_from_directory(directory.iterdir(), halves_for(choice or "both"))
