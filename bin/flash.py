#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
import argparse
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, Protocol, TextIO, TypedDict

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
type KeymapOrigin = Literal["snapshot", "git"]

REPO_ROOT: Final = Path(__file__).resolve().parent.parent
DEFAULT_FIRMWARE_DIR: Final = REPO_ROOT / "firmware"
PHYSICAL_LAYOUT: Final = REPO_ROOT / "config" / "boards" / "arm" / "adv360" / "adv360-layouts.dtsi"
KEYMAP_PATH_IN_REPO: Final = "config/adv360.keymap"

KEYMAP_DRAWER: Final = "keymap-drawer==0.23.0"
KEYMAP_DRAWER_PYTHON: Final = "3.14"
# The first parse also installs keymap-drawer and its Python, so it gets far more time than a draw.
KEYMAP_PARSE_TIMEOUT_S: Final = 600.0
KEYMAP_DRAW_TIMEOUT_S: Final = 120.0
GIT_LOCAL_TIMEOUT_S: Final = 30.0
GIT_FETCH_TIMEOUT_S: Final = 120.0

VOLUMES_ROOT: Final = Path("/Volumes")
UF2_INFO_FILE: Final = "INFO_UF2.TXT"
DEFAULT_DRIVE_TIMEOUT_S: Final = 120.0
DRIVE_GONE_TIMEOUT_S: Final = 30.0
COPY_VANISH_GRACE_S: Final = 5.0
DRIVE_POLL_INTERVAL_S: Final = 0.5
MAX_ZIP_MEMBER_BYTES: Final = 16 * 1024 * 1024

NO_COMMIT: Final = "xxxxxx"
FIRMWARE_NAME: Final = re.compile(
    r"(?P<timestamp>\d{12})-(?P<commit>[0-9a-f]{4,40}|x{6})-(?P<half>left|right)(?P<clique>-clique)?\.uf2"
)
# A layer of plain keys is written inline as a flow sequence that may wrap onto further lines.
LAYER_KEY: Final = re.compile(
    r"  (?P<name>'(?:[^']|'')*'|\"(?:[^\"\\]|\\.)*\"|(?:[^\s'\"-]|-\S)(?:[^:]|:\S)*):(?: \[.*)?"
)
UNSAFE_FILE_CHARS: Final = re.compile(r"[^A-Za-z0-9_-]+")

BOOTLOADER_PROMPTS: Final[Mapping[Half, str]] = {
    "left": "Connect the left half by USB and press Mod+macro1 (or its reset button).",
    "right": "Connect the right half by USB and press Mod+macro3 (or its reset button).",
}
POWER_CYCLE_HINT: Final = "Switch both halves off, then switch the left half back on."


class FirmwareSelectionError(Exception):
    pass


class KeymapLookupError(Exception):
    pass


class CommandError(Exception):
    pass


class RenderError(Exception):
    pass


class DriveTimeoutError(Exception):
    pass


class FlashError(Exception):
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
    wanted = " and ".join(halves)
    if not builds:
        raise FirmwareSelectionError(
            f"no {wanted} firmware (<timestamp>-<commit>-<half>.uf2) found"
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
        return select_from_directory(source.iterdir(), halves_for(choice or "both"))
    if not source.is_file():
        raise FirmwareSelectionError(f"{source} does not exist")
    match source.suffix.lower():
        case ".uf2":
            return select_single_file(source, choice)
        case ".zip":
            extracted = extract_firmware_zip(source, workdir)
            return select_from_directory(extracted.iterdir(), halves_for(choice or "both"))
        case _:
            raise FirmwareSelectionError(
                f"{source.name} is neither a .uf2 file, a directory nor a .zip"
            )


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def __call__(self, args: Sequence[str], *, timeout: float) -> CommandResult: ...


def run_command(args: Sequence[str], *, timeout: float) -> CommandResult:
    try:
        completed = subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as err:
        raise CommandError(f"{' '.join(args[:2])} timed out after {timeout:.0f} s") from err
    except OSError as err:
        raise CommandError(f"cannot run {args[0]}: {err}") from err
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def last_line(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else "no output"


@dataclass(frozen=True)
class Keymap:
    sha: str
    origin: KeymapOrigin
    text: str


@dataclass(frozen=True)
class Skipped:
    reason: str


class KeymapHistory(Protocol):
    def keymap_at(self, sha: str) -> str: ...


class GitKeymapHistory:
    def __init__(self, repo: Path, run: CommandRunner) -> None:
        self.__repo = repo
        self.__run = run

    def keymap_at(self, sha: str) -> str:
        if not self.__has_commit(sha):
            self.__fetch()
            if not self.__has_commit(sha):
                raise KeymapLookupError(
                    f"commit {sha} is neither in the local repository nor on origin"
                )
        shown = self.__git(["show", f"{sha}:{KEYMAP_PATH_IN_REPO}"], GIT_LOCAL_TIMEOUT_S)
        if shown.returncode != 0:
            raise KeymapLookupError(f"{KEYMAP_PATH_IN_REPO} does not exist at commit {sha}")
        return shown.stdout

    def __has_commit(self, sha: str) -> bool:
        return (
            self.__git(["cat-file", "-e", f"{sha}^{{commit}}"], GIT_LOCAL_TIMEOUT_S).returncode == 0
        )

    def __fetch(self) -> None:
        fetched = self.__git(["fetch", "--quiet", "origin"], GIT_FETCH_TIMEOUT_S)
        if fetched.returncode != 0:
            raise KeymapLookupError(f"git fetch origin failed: {last_line(fetched.stderr)}")

    def __git(self, args: Sequence[str], timeout: float) -> CommandResult:
        try:
            return self.__run(["git", "-C", str(self.__repo), *args], timeout=timeout)
        except CommandError as err:
            raise KeymapLookupError(str(err)) from err


def resolve_keymap(firmware: Firmware, history: KeymapHistory) -> Keymap | Skipped:
    sha = firmware.sha
    if sha is None:
        return Skipped(f"{firmware.path.name} carries no commit ({NO_COMMIT}: built outside git)")
    snapshot = firmware.snapshot_path
    try:
        return Keymap(sha, "snapshot", snapshot.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    except OSError as err:
        return Skipped(f"cannot read the keymap snapshot {snapshot}: {err}")
    except UnicodeDecodeError as err:
        return Skipped(f"the keymap snapshot {snapshot} is not UTF-8 text ({err})")
    try:
        return Keymap(sha, "git", history.keymap_at(sha))
    except KeymapLookupError as err:
        return Skipped(
            f"there is no keymap snapshot {snapshot.name} next to the firmware, and {err}"
        )


@dataclass(frozen=True)
class Layer:
    index: int
    name: str
    file: str


def unquote_yaml_scalar(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] == "'":
        return text[1:-1].replace("''", "'")
    if len(text) >= 2 and text[0] == text[-1] == '"':
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return text[1:-1]
        return value if isinstance(value, str) else text[1:-1]
    return text


def parse_layer_names(yaml_text: str) -> tuple[str, ...]:
    names: list[str] = []
    in_layers = False
    for raw in yaml_text.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if not line.startswith(" "):
            in_layers = line == "layers:"
            continue
        if in_layers and (match := LAYER_KEY.fullmatch(line)):
            names.append(unquote_yaml_scalar(match["name"]))
    return tuple(names)


def layer_file_name(index: int, name: str) -> str:
    slug = UNSAFE_FILE_CHARS.sub("_", name).strip("_") or "layer"
    return f"{index:02d}-{slug}.svg"


class KeymapRenderer:
    def __init__(self, run: CommandRunner, layout: Path) -> None:
        self.__run = run
        self.__layout = layout

    def render(self, keymap_text: str, destination: Path) -> tuple[Layer, ...]:
        with tempfile.TemporaryDirectory(prefix="adv360-render-") as work:
            # keymap-drawer names the keyboard after the file, so the copy keeps the real name.
            source = Path(work) / "adv360.keymap"
            parsed = Path(work) / "keymap.yaml"
            source.write_text(keymap_text, encoding="utf-8")
            self.__keymap(["parse", "-z", str(source), "-o", str(parsed)], KEYMAP_PARSE_TIMEOUT_S)
            try:
                names = parse_layer_names(parsed.read_text(encoding="utf-8"))
            except UnicodeDecodeError as err:
                raise RenderError(f"keymap parse wrote text that is not UTF-8 ({err})") from err
            if not names:
                raise RenderError("keymap-drawer found no layers in the keymap")
            layers = tuple(
                Layer(index, name, layer_file_name(index, name)) for index, name in enumerate(names)
            )
            for layer in layers:
                output = destination / layer.file
                self.__keymap(
                    [
                        "draw",
                        "-d",
                        str(self.__layout),
                        "-s",
                        layer.name,
                        "-o",
                        str(output),
                        str(parsed),
                    ],
                    KEYMAP_DRAW_TIMEOUT_S,
                )
                if not output.is_file():
                    raise RenderError(f"keymap-drawer wrote no {layer.file}")
            return layers

    def __keymap(self, args: Sequence[str], timeout: float) -> None:
        command = [
            "uvx",
            "--python",
            KEYMAP_DRAWER_PYTHON,
            "--from",
            KEYMAP_DRAWER,
            "keymap",
            *args,
        ]
        try:
            result = self.__run(command, timeout=timeout)
        except CommandError as err:
            raise RenderError(str(err)) from err
        if result.returncode != 0:
            raise RenderError(f"keymap {args[0]} failed: {last_line(result.stderr)}")


def xdg_dir(env: Mapping[str, str], variable: str, fallback: Path) -> Path:
    value = env.get(variable, "")
    return Path(value) if value and Path(value).is_absolute() else fallback


def state_file_path(env: Mapping[str, str], home: Path) -> Path:
    return xdg_dir(env, "XDG_STATE_HOME", home / ".local" / "state") / "keyboard" / "adv360.json"


def renders_root(env: Mapping[str, str], home: Path) -> Path:
    return xdg_dir(env, "XDG_DATA_HOME", home / ".local" / "share") / "keyboard" / "adv360"


def stage_renders_dir(root: Path, sha: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f".{sha}.", dir=root))


def promote_renders(staging: Path, root: Path, sha: str) -> Path:
    destination = root / sha
    if destination.exists():
        shutil.rmtree(destination)
    staging.rename(destination)
    return destination


class LayerDocument(TypedDict):
    index: int
    name: str
    file: str


class StateDocument(TypedDict):
    sha: str
    firmware: str
    flashed_at: str
    keymap_source: KeymapOrigin
    renders_dir: str
    layers: list[LayerDocument]


class UnknownStateDocument(TypedDict):
    sha: None
    firmware: str
    flashed_at: str
    reason: str


def utc_timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_state(
    firmware: Firmware, keymap: Keymap, renders: Path, layers: Sequence[Layer], flashed_at: datetime
) -> StateDocument:
    return {
        "sha": keymap.sha,
        "firmware": firmware.path.name,
        "flashed_at": utc_timestamp(flashed_at),
        "keymap_source": keymap.origin,
        "renders_dir": str(renders),
        "layers": [
            {"index": layer.index, "name": layer.name, "file": layer.file} for layer in layers
        ],
    }


def build_unknown_state(
    firmware: Firmware, reason: str, flashed_at: datetime
) -> UnknownStateDocument:
    return {
        "sha": None,
        "firmware": firmware.path.name,
        "flashed_at": utc_timestamp(flashed_at),
        "reason": reason,
    }


def write_state(path: Path, document: StateDocument | UnknownStateDocument) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as out:
            json.dump(document, out, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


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


@dataclass(frozen=True)
class PreparedRecord:
    keymap: Keymap
    staging: Path
    layers: tuple[Layer, ...]


@dataclass(frozen=True)
class Options:
    source: Path
    half: HalfChoice | None
    drive_timeout: float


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


def parse_half_choice(value: str | None) -> HalfChoice | None:
    match value:
        case None:
            return None
        case "left" | "right" | "both":
            return value
        case _:
            raise ValueError(f"unknown half {value!r}")


def parse_options(argv: Sequence[str] | None) -> Options:
    parser = argparse.ArgumentParser(
        description="Copy Advantage360 Pro firmware to a half in bootloader mode and record the flashed keymap."
    )
    parser.add_argument(
        "source",
        nargs="?",
        type=Path,
        default=DEFAULT_FIRMWARE_DIR,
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
    options = parse_options(argv)
    with tempfile.TemporaryDirectory(prefix="adv360-flash-") as workdir:
        try:
            plan = resolve_plan(options.source, options.half, Path(workdir))
        except FirmwareSelectionError as err:
            print(f"error: {err}", file=sys.stderr)
            return 2
        flasher = Flasher(
            watcher=DriveWatcher(),
            history=GitKeymapHistory(REPO_ROOT, run_command),
            renderer=KeymapRenderer(run_command, PHYSICAL_LAYOUT),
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


if __name__ == "__main__":
    sys.exit(main())
