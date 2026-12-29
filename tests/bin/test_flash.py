import io
import json
import os
import stat
import sys
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO

import flash
import pytest

SHA = "1a2b3c4"
OLDER = "202601010900"
NEWER = "202601020900"
FLASHED_AT = datetime(2026, 3, 4, 2, 6, 7, tzinfo=timezone(timedelta(hours=4)))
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
    flash.Layer(0, "Base", "00-Base.svg"),
    flash.Layer(1, "Num Pad / F", "01-Num_Pad_F.svg"),
    flash.Layer(2, "on", "02-on.svg"),
)


def ok(stdout: str = "") -> flash.CommandResult:
    return flash.CommandResult(0, stdout, "")


def failed(stderr: str = "") -> flash.CommandResult:
    return flash.CommandResult(1, "", stderr)


def touch(path: Path, data: bytes = b"uf2") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def firmware_at(path: Path) -> flash.Firmware:
    firmware = flash.parse_firmware_name(path)
    assert firmware is not None
    return firmware


def names(plan: Sequence[flash.Firmware]) -> list[str]:
    return [firmware.path.name for firmware in plan]


class ScriptedGit:
    def __init__(self, replies: Sequence[flash.CommandResult | flash.CommandError]) -> None:
        self.__replies = list(replies)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args: Sequence[str], *, timeout: float) -> flash.CommandResult:
        self.calls.append(tuple(args))
        assert timeout > 0
        reply = self.__replies.pop(0)
        if isinstance(reply, flash.CommandError):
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

    def __call__(self, args: Sequence[str], *, timeout: float) -> flash.CommandResult:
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
            raise flash.KeymapLookupError("git fetch origin failed: offline")
        return self.__text


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class ScriptedVolumes:
    def __init__(self, *snapshots: set[str]) -> None:
        self.__snapshots = [
            frozenset(Path("/fake") / drive for drive in mounted) for mounted in snapshots
        ]

    def __call__(self) -> frozenset[Path]:
        if len(self.__snapshots) > 1:
            return self.__snapshots.pop(0)
        return self.__snapshots[0]


def watcher_over(volumes: ScriptedVolumes, clock: FakeClock) -> flash.DriveWatcher:
    return flash.DriveWatcher(volumes, clock.monotonic, clock.sleep, poll_interval=1.0)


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

    def watcher(self) -> flash.DriveWatcher:
        return flash.DriveWatcher(
            self.list_volumes, self.__clock.monotonic, self.sleep, poll_interval=1.0
        )


@dataclass
class Rig:
    flasher: flash.Flasher
    bootloader: FakeBootloader
    drawer: FakeKeymapDrawer
    history: FakeHistory
    renders: Path
    state_file: Path
    out: io.StringIO

    def flash(self, *paths: Path) -> int:
        return self.flasher.flash([firmware_at(path) for path in paths], drive_timeout=10.0)

    def render_entries(self) -> list[str]:
        if not self.renders.is_dir():
            return []
        return sorted(entry.name for entry in self.renders.iterdir())


def make_rig(
    tmp_path: Path,
    *,
    drawer: FakeKeymapDrawer | None = None,
    history: FakeHistory | None = None,
    renders: Path | None = None,
    state_file: Path | None = None,
    connects: bool = True,
    reboots: bool = True,
    drives: Sequence[str] = ("ADV360PRO",),
    already_mounted: Sequence[str] = (),
) -> Rig:
    renders = renders or tmp_path / "data" / "renders"
    state_file = state_file or tmp_path / "state" / "adv360.json"
    drawer = drawer or FakeKeymapDrawer()
    history = history or FakeHistory()
    out = io.StringIO()
    bootloader = FakeBootloader(
        tmp_path / "volumes",
        connects=connects,
        reboots=reboots,
        drives=drives,
        already_mounted=already_mounted,
    )
    flasher = flash.Flasher(
        watcher=bootloader.watcher(),
        history=history,
        renderer=flash.KeymapRenderer(drawer, tmp_path / "layout.dtsi"),
        renders=renders,
        state_file=state_file,
        now=lambda: FLASHED_AT,
        out=out,
    )
    return Rig(flasher, bootloader, drawer, history, renders, state_file, out)


def build_with_snapshot(directory: Path, *, sha: str = SHA) -> tuple[Path, Path]:
    left = touch(directory / f"{NEWER}-{sha}-left.uf2", b"LEFT IMAGE")
    right = touch(directory / f"{NEWER}-{sha}-right.uf2", b"RIGHT IMAGE")
    (directory / f"{NEWER}-{sha}.keymap").write_text(KEYMAP_TEXT, encoding="utf-8")
    return left, right


class TestParseFirmwareName:
    @pytest.mark.parametrize(
        ("name", "commit", "sha", "half", "clique"),
        [
            (f"{NEWER}-1a2b3c4-left.uf2", "1a2b3c4", "1a2b3c4", "left", False),
            (f"{NEWER}-1a2b3c4-right.uf2", "1a2b3c4", "1a2b3c4", "right", False),
            (f"{NEWER}-1a2b3c4-left-clique.uf2", "1a2b3c4", "1a2b3c4", "left", True),
            (f"{NEWER}-1a2b3c4-right-clique.uf2", "1a2b3c4", "1a2b3c4", "right", True),
            (f"{NEWER}-xxxxxx-left-clique.uf2", "xxxxxx", None, "left", True),
            (f"{NEWER}-{'a' * 40}-left.uf2", "a" * 40, "a" * 40, "left", False),
            (f"{NEWER}-abcd-right.uf2", "abcd", "abcd", "right", False),
        ],
    )
    def test_firmware_names_are_read(
        self, name: str, commit: str, sha: str | None, half: str, clique: bool
    ) -> None:
        path = Path("/builds") / name

        firmware = firmware_at(path)

        assert (firmware.path, firmware.timestamp, firmware.commit) == (path, NEWER, commit)
        assert (firmware.sha, firmware.half, firmware.clique) == (sha, half, clique)
        assert firmware.snapshot_path == Path("/builds") / f"{NEWER}-{commit}.keymap"

    @pytest.mark.parametrize(
        "name",
        [
            "settings-reset.uf2",
            "left.uf2",
            f"{NEWER}-1a2b3c4-middle.uf2",
            f"{NEWER}-1a2b3c4-left.bin",
            f"{NEWER}-1a2b3c4-left.uf2.part",
            f"copy-{NEWER}-1a2b3c4-left.uf2",
            f"{NEWER[:-1]}-1a2b3c4-left.uf2",
            f"{NEWER}-abc-left.uf2",
            f"{NEWER}-{'a' * 41}-left.uf2",
            f"{NEWER}-1a2b3cg-left.uf2",
            f"{NEWER}-xxxxx-left.uf2",
            f"{NEWER}-1a2b3c4-left-studio.uf2",
        ],
    )
    def test_other_names_are_not_firmware(self, name: str) -> None:
        assert flash.parse_firmware_name(Path(name)) is None


class TestSelectFromDirectory:
    def test_newest_pair_wins_and_is_ordered_left_first(self) -> None:
        paths = [
            Path(f"{OLDER}-aaaaaaa-left.uf2"),
            Path(f"{NEWER}-bbbbbbb-right.uf2"),
            Path(f"{OLDER}-aaaaaaa-right.uf2"),
            Path("settings-reset.uf2"),
            Path(f"{NEWER}-bbbbbbb-left.uf2"),
        ]

        plan = flash.select_from_directory(paths, ("left", "right"))

        assert names(plan) == [f"{NEWER}-bbbbbbb-left.uf2", f"{NEWER}-bbbbbbb-right.uf2"]

    @pytest.mark.parametrize(("present", "missing"), [("left", "right"), ("right", "left")])
    def test_newest_build_lacking_a_half_is_refused_rather_than_mixed(
        self, present: str, missing: str
    ) -> None:
        paths = [
            Path(f"{OLDER}-aaaaaaa-left.uf2"),
            Path(f"{OLDER}-aaaaaaa-right.uf2"),
            Path(f"{NEWER}-bbbbbbb-{present}.uf2"),
        ]

        with pytest.raises(flash.FirmwareSelectionError, match=f"has no {missing} half"):
            flash.select_from_directory(paths, ("left", "right"))

    def test_one_half_takes_the_newest_build_that_has_it(self) -> None:
        paths = [Path(f"{OLDER}-aaaaaaa-right.uf2"), Path(f"{NEWER}-bbbbbbb-left.uf2")]

        plan = flash.select_from_directory(paths, ("right",))

        assert names(plan) == [f"{OLDER}-aaaaaaa-right.uf2"]

    @pytest.mark.parametrize(
        "second",
        [f"{NEWER}-bbbbbbb-left.uf2", f"{NEWER}-aaaaaaa-left-clique.uf2"],
        ids=["other-commit", "other-variant"],
    )
    def test_two_builds_at_the_newest_timestamp_are_ambiguous(self, second: str) -> None:
        first = f"{NEWER}-aaaaaaa-left.uf2"

        with pytest.raises(flash.FirmwareSelectionError, match="share the newest") as caught:
            flash.select_from_directory([Path(first), Path(second)], ("left",))

        assert first in str(caught.value)
        assert second in str(caught.value)

    def test_shared_timestamp_among_older_builds_does_not_matter(self) -> None:
        paths = [
            Path(f"{OLDER}-aaaaaaa-left.uf2"),
            Path(f"{OLDER}-bbbbbbb-left.uf2"),
            Path(f"{NEWER}-ccccccc-left.uf2"),
        ]

        assert names(flash.select_from_directory(paths, ("left",))) == [f"{NEWER}-ccccccc-left.uf2"]

    @pytest.mark.parametrize(
        "paths",
        [[], [Path("settings-reset.uf2"), Path("notes.txt")], [Path(f"{NEWER}-aaaaaaa-left.uf2")]],
        ids=["empty", "unrelated", "only-the-other-half"],
    )
    def test_nothing_to_flash_is_an_error(self, paths: list[Path]) -> None:
        with pytest.raises(flash.FirmwareSelectionError, match="no right firmware"):
            flash.select_from_directory(paths, ("right",))


class TestResolvePlan:
    @pytest.mark.parametrize(
        ("choice", "expected"),
        [
            (None, ["left", "right"]),
            ("both", ["left", "right"]),
            ("left", ["left"]),
            ("right", ["right"]),
        ],
    )
    def test_directory_honours_the_half_choice(
        self, tmp_path: Path, choice: flash.HalfChoice | None, expected: list[str]
    ) -> None:
        build_with_snapshot(tmp_path / "firmware")

        plan = flash.resolve_plan(tmp_path / "firmware", choice, tmp_path)

        assert [firmware.half for firmware in plan] == expected

    @pytest.mark.parametrize("half", ["left", "right"])
    def test_single_file_without_a_choice_flashes_its_own_half(
        self, tmp_path: Path, half: str
    ) -> None:
        source = touch(tmp_path / f"{NEWER}-{SHA}-{half}.uf2")

        plan = flash.resolve_plan(source, None, tmp_path)

        assert [(firmware.path, firmware.half) for firmware in plan] == [(source, half)]

    def test_single_file_accepts_its_own_half_named_explicitly(self, tmp_path: Path) -> None:
        source = touch(tmp_path / f"{NEWER}-{SHA}-right.uf2")

        assert names(flash.resolve_plan(source, "right", tmp_path)) == [source.name]

    @pytest.mark.parametrize("choice", ["right", "both"])
    def test_single_file_refuses_a_choice_it_cannot_satisfy(
        self, tmp_path: Path, choice: flash.HalfChoice
    ) -> None:
        source = touch(tmp_path / f"{NEWER}-{SHA}-left.uf2")

        with pytest.raises(flash.FirmwareSelectionError, match=f"left half firmware, not {choice}"):
            flash.resolve_plan(source, choice, tmp_path)

    @pytest.mark.parametrize(
        ("name", "reason"),
        [("settings-reset.uf2", "half is unknown"), ("notes.txt", "neither a .uf2 file")],
    )
    def test_unusable_single_file_is_refused(self, tmp_path: Path, name: str, reason: str) -> None:
        source = touch(tmp_path / name)

        with pytest.raises(flash.FirmwareSelectionError, match=reason):
            flash.resolve_plan(source, "left", tmp_path)

    def test_missing_source_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(flash.FirmwareSelectionError, match="does not exist"):
            flash.resolve_plan(tmp_path / "nowhere", None, tmp_path)

    def test_artifact_zip_yields_both_halves_and_keeps_the_snapshot(self, tmp_path: Path) -> None:
        archive = tmp_path / "firmware-clique.ZIP"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr(f"{NEWER}-{SHA}-right.uf2", b"RIGHT")
            bundle.writestr(f"{NEWER}-{SHA}-left.uf2", b"LEFT")
            bundle.writestr(f"{NEWER}-{SHA}.keymap", KEYMAP_TEXT)
        workdir = tmp_path / "work"
        workdir.mkdir()

        plan = flash.resolve_plan(archive, None, workdir)

        assert [firmware.path.read_bytes() for firmware in plan] == [b"LEFT", b"RIGHT"]
        assert plan[0].snapshot_path.read_text(encoding="utf-8") == KEYMAP_TEXT


class TestExtractFirmwareZip:
    def test_members_land_flat_by_base_name_and_cannot_escape(self, tmp_path: Path) -> None:
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("deep/er/nested.uf2", b"nested")
            bundle.writestr("../../escaped.uf2", b"escaped")
            bundle.writestr("/absolute/rooted.keymap", b"rooted")
            bundle.writestr("folder.uf2/", b"")
            bundle.writestr("readme.txt", b"skip me")
            bundle.writestr("run.sh", b"skip me")
        destination = tmp_path / "a" / "b"
        destination.mkdir(parents=True)

        flash.extract_firmware_zip(archive, destination)

        assert sorted(path for path in tmp_path.rglob("*") if path.is_file()) == sorted(
            [
                archive,
                destination / "escaped.uf2",
                destination / "nested.uf2",
                destination / "rooted.keymap",
            ]
        )
        assert (destination / "escaped.uf2").read_bytes() == b"escaped"

    def test_member_at_the_size_limit_is_extracted(self, tmp_path: Path) -> None:
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("big.uf2", bytes(flash.MAX_ZIP_MEMBER_BYTES))

        flash.extract_firmware_zip(archive, tmp_path)

        assert (tmp_path / "big.uf2").stat().st_size == flash.MAX_ZIP_MEMBER_BYTES

    def test_member_over_the_size_limit_is_refused_and_not_written(self, tmp_path: Path) -> None:
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("big.uf2", bytes(flash.MAX_ZIP_MEMBER_BYTES + 1))

        with pytest.raises(flash.FirmwareSelectionError, match="too large"):
            flash.extract_firmware_zip(archive, tmp_path)

        assert not (tmp_path / "big.uf2").exists()

    @pytest.mark.parametrize("content", [b"", b"not a zip at all"], ids=["empty", "garbage"])
    def test_file_that_is_not_a_zip_is_a_selection_error(
        self, tmp_path: Path, content: bytes
    ) -> None:
        archive = touch(tmp_path / "artifact.zip", content)

        with pytest.raises(flash.FirmwareSelectionError, match="cannot read"):
            flash.extract_firmware_zip(archive, tmp_path)

    def test_corrupted_member_data_is_a_selection_error(self, tmp_path: Path) -> None:
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("a.uf2", b"firmware" * 512)
        with zipfile.ZipFile(archive) as bundle:
            member = bundle.getinfo("a.uf2")
        damaged = bytearray(archive.read_bytes())
        data_start = member.header_offset + 30 + len(member.filename) + len(member.extra)
        damaged[data_start : data_start + 8] = b"\xff" * 8
        archive.write_bytes(damaged)

        with pytest.raises(flash.FirmwareSelectionError, match="cannot read"):
            flash.extract_firmware_zip(archive, tmp_path)

    def test_damaged_lzma_member_is_a_selection_error(self, tmp_path: Path) -> None:
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_LZMA) as bundle:
            bundle.writestr("a.uf2", b"firmware" * 512)
        with zipfile.ZipFile(archive) as bundle:
            member = bundle.getinfo("a.uf2")
        damaged = bytearray(archive.read_bytes())
        data_start = member.header_offset + 30 + len(member.filename) + len(member.extra)
        # Past the 4-byte zip LZMA header and 5 property bytes, so the stream itself is damaged.
        stream_start = data_start + 9
        damaged[stream_start : stream_start + 8] = b"\xff" * 8
        archive.write_bytes(damaged)

        with pytest.raises(flash.FirmwareSelectionError, match="cannot read"):
            flash.extract_firmware_zip(archive, tmp_path)

    @pytest.mark.parametrize(
        ("members", "clash"),
        [
            (
                (f"a/{NEWER}-{SHA}-left.uf2", f"b/{NEWER}-{SHA}-left.uf2"),
                f"{NEWER}-{SHA}-left.uf2",
            ),
            (
                (f"{NEWER}-{SHA}.keymap", f"{NEWER}-{SHA.upper()}.keymap"),
                f"{NEWER}-{SHA.upper()}.keymap",
            ),
            (
                (f"{NEWER}-{SHA}-left.uf2", f"old/{NEWER}-{SHA.upper()}-left.uf2"),
                f"{NEWER}-{SHA.upper()}-left.uf2",
            ),
        ],
        ids=["same-name-two-folders", "keymap-differs-by-case", "uf2-differs-by-case"],
    )
    def test_clashing_member_names_are_refused_before_anything_is_written(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        members: tuple[str, str],
        clash: str,
    ) -> None:
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr(f"{NEWER}-{SHA}-right.uf2", b"RIGHT")
            for name in members:
                bundle.writestr(name, name.encode())
        destination = tmp_path / "work"
        destination.mkdir()
        message = (
            f"artifact.zip holds several members named {clash} ({members[0]}, {members[1]}); "
            "unpack it and pass one file"
        )

        with pytest.raises(flash.FirmwareSelectionError) as caught:
            flash.extract_firmware_zip(archive, destination)

        assert str(caught.value) == message
        assert list(destination.iterdir()) == []
        assert flash.main([str(archive)]) == 2
        assert capsys.readouterr().err == f"error: {message}\n"

    def test_clashing_names_among_ignored_members_do_not_matter(self, tmp_path: Path) -> None:
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("a/readme.txt", b"one")
            bundle.writestr("b/readme.txt", b"two")
            bundle.writestr("a.uf2", b"image")
        destination = tmp_path / "work"
        destination.mkdir()

        flash.extract_firmware_zip(archive, destination)

        assert list(destination.iterdir()) == [destination / "a.uf2"]

    @pytest.mark.parametrize(
        ("flag_bits", "method", "cause"),
        [
            (0x1, zipfile.ZIP_STORED, RuntimeError),
            (0x0, 99, NotImplementedError),
        ],
        ids=["encrypted", "unsupported-compression"],
    )
    def test_member_that_cannot_be_decoded_is_a_selection_error(
        self, tmp_path: Path, flag_bits: int, method: int, cause: type[RuntimeError]
    ) -> None:
        archive = tmp_path / "artifact.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("a.uf2", b"firmware")
        rewrite_zip_member_headers(archive, flag_bits=flag_bits, method=method)
        with zipfile.ZipFile(archive) as bundle:
            member = bundle.getinfo("a.uf2")
        assert (member.flag_bits & 0x1, member.compress_type) == (flag_bits, method)

        with pytest.raises(flash.FirmwareSelectionError, match="cannot read") as caught:
            flash.extract_firmware_zip(archive, tmp_path)

        assert type(caught.value.__cause__) is cause
        assert not (tmp_path / "a.uf2").exists()


def rewrite_zip_member_headers(archive: Path, *, flag_bits: int, method: int) -> None:
    data = bytearray(archive.read_bytes())
    # The flags and method sit at different offsets in the local and central directory headers.
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = data.index(signature) + offset
        data[start : start + 4] = flag_bits.to_bytes(2, "little") + method.to_bytes(2, "little")
    archive.write_bytes(data)


class TestResolveKeymap:
    def test_firmware_without_a_commit_is_skipped(self, tmp_path: Path) -> None:
        history = FakeHistory(KEYMAP_TEXT)
        firmware = firmware_at(tmp_path / f"{NEWER}-xxxxxx-left.uf2")
        firmware.snapshot_path.write_text(KEYMAP_TEXT, encoding="utf-8")

        result = flash.resolve_keymap(firmware, history)

        assert isinstance(result, flash.Skipped)
        assert "carries no commit" in result.reason
        assert history.asked == []

    def test_snapshot_beside_the_firmware_wins_over_git(self, tmp_path: Path) -> None:
        history = FakeHistory("from git")
        firmware = firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2")
        firmware.snapshot_path.write_text("from snapshot", encoding="utf-8")

        result = flash.resolve_keymap(firmware, history)

        assert result == flash.Keymap(SHA, "snapshot", "from snapshot")
        assert history.asked == []

    def test_git_supplies_the_keymap_when_there_is_no_snapshot(self, tmp_path: Path) -> None:
        history = FakeHistory("from git")
        (tmp_path / f"{OLDER}-{SHA}.keymap").write_text("another build", encoding="utf-8")

        result = flash.resolve_keymap(firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2"), history)

        assert result == flash.Keymap(SHA, "git", "from git")
        assert history.asked == [SHA]

    def test_reason_names_both_missing_sources(self, tmp_path: Path) -> None:
        firmware = firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2")

        result = flash.resolve_keymap(firmware, FakeHistory())

        assert isinstance(result, flash.Skipped)
        assert firmware.snapshot_path.name in result.reason
        assert "git fetch origin failed: offline" in result.reason

    def test_unreadable_snapshot_is_skipped_without_falling_back_to_git(
        self, tmp_path: Path
    ) -> None:
        history = FakeHistory("from git")
        firmware = firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2")
        firmware.snapshot_path.mkdir()

        result = flash.resolve_keymap(firmware, history)

        assert isinstance(result, flash.Skipped)
        assert "cannot read the keymap snapshot" in result.reason
        assert history.asked == []


class TestGitKeymapHistory:
    repo = Path("/repo")

    def git(self, *args: str) -> tuple[str, ...]:
        return ("git", "-C", str(self.repo), *args)

    def test_present_commit_is_shown_without_fetching(self) -> None:
        runner = ScriptedGit([ok(), ok(KEYMAP_TEXT)])

        text = flash.GitKeymapHistory(self.repo, runner).keymap_at(SHA)

        assert text == KEYMAP_TEXT
        assert runner.calls == [
            self.git("cat-file", "-e", f"{SHA}^{{commit}}"),
            self.git("show", f"{SHA}:config/adv360.keymap"),
        ]

    def test_missing_commit_is_fetched_then_shown(self) -> None:
        runner = ScriptedGit([failed(), ok(), ok(), ok(KEYMAP_TEXT)])

        text = flash.GitKeymapHistory(self.repo, runner).keymap_at(SHA)

        assert text == KEYMAP_TEXT
        assert runner.calls == [
            self.git("cat-file", "-e", f"{SHA}^{{commit}}"),
            self.git("fetch", "--quiet", "origin"),
            self.git("cat-file", "-e", f"{SHA}^{{commit}}"),
            self.git("show", f"{SHA}:config/adv360.keymap"),
        ]

    @pytest.mark.parametrize(
        ("replies", "reason"),
        [
            (
                [failed(), failed("hint\nfatal: could not read from remote\n\n")],
                "git fetch origin failed: fatal: could not read from remote",
            ),
            ([failed(), failed()], "git fetch origin failed: no output"),
            ([failed(), ok(), failed()], "neither in the local repository nor on origin"),
            ([ok(), failed("fatal: path")], f"does not exist at commit {SHA}"),
            ([flash.CommandError("git -C timed out")], "timed out"),
            ([failed(), flash.CommandError("cannot run git: gone")], "cannot run git"),
            ([ok(), flash.CommandError("git -C timed out")], "timed out"),
        ],
        ids=[
            "fetch-fails",
            "fetch-fails-silently",
            "still-missing",
            "show-fails",
            "runner-fails-on-check",
            "runner-fails-on-fetch",
            "runner-fails-on-show",
        ],
    )
    def test_every_failure_is_a_lookup_error(
        self, replies: list[flash.CommandResult | flash.CommandError], reason: str
    ) -> None:
        runner = ScriptedGit(replies)

        with pytest.raises(flash.KeymapLookupError, match=reason):
            flash.GitKeymapHistory(self.repo, runner).keymap_at(SHA)

        assert len(runner.calls) == len(replies)


class TestRunCommand:
    def test_output_and_exit_code_are_returned_not_raised(self) -> None:
        script = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"

        result = flash.run_command([sys.executable, "-c", script], timeout=30.0)

        assert result == flash.CommandResult(3, "out\n", "err\n")

    def test_undecodable_output_is_replaced(self) -> None:
        script = "import sys; sys.stdout.buffer.write(b'a\\xffb')"

        result = flash.run_command([sys.executable, "-c", script], timeout=30.0)

        assert result.stdout == "a\ufffdb"

    def test_timeout_is_a_command_error(self) -> None:
        with pytest.raises(flash.CommandError, match="timed out"):
            flash.run_command([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.2)

    def test_missing_program_is_a_command_error(self, tmp_path: Path) -> None:
        with pytest.raises(flash.CommandError, match="cannot run"):
            flash.run_command([str(tmp_path / "no-such-program")], timeout=5.0)


class TestParseLayerNames:
    def test_block_layers_are_listed_in_order_and_other_sections_ignored(self) -> None:
        assert flash.parse_layer_names(DRAWER_YAML) == ("Base", "Num Pad / F", "on")

    def test_layer_of_plain_keys_written_inline_is_listed(self) -> None:
        # Verbatim keymap-drawer 0.23.0 output for a layer holding only plain keys.
        yaml_text = """\
layout: {zmk_keyboard: plain}
layers:
  Base: [A, B, C, Fn]
  Fn:
  - F1
  - F2
  - F3
  - {type: held}
"""

        assert flash.parse_layer_names(yaml_text) == ("Base", "Fn")

    def test_inline_layer_with_a_quoted_name_is_listed_under_that_name(self) -> None:
        yaml_text = "layers:\n  'a: b': [A, B]\n  Fn: [C]\n"

        assert flash.parse_layer_names(yaml_text) == ("a: b", "Fn")

    def test_colons_inside_inline_keys_do_not_become_part_of_the_name(self) -> None:
        yaml_text = "layers:\n  Base: [A, 'x: y', ': ', 'z:']\n  Fn: ['b: c', D]\n"

        assert flash.parse_layer_names(yaml_text) == ("Base", "Fn")

    def test_wrapped_inline_layer_is_listed_once_and_the_next_layer_is_found(self) -> None:
        yaml_text = """\
layers:
  Base: [A, B, C, D, E, F, G, H, I, J, K, L, M, N, O, P, Q, R, S, T, U, V, W, X, Y,
    Z, 'key: value', Fn]
  Fn:
  - F1
  - {type: held}
combos:
- p: [0, 1]
  k: Esc
"""

        assert flash.parse_layer_names(yaml_text) == ("Base", "Fn")

    @pytest.mark.parametrize(
        ("key", "name"),
        [
            ("Base", "Base"),
            ("'1'", "1"),
            ("'a: b'", "a: b"),
            ("'it''s'", "it's"),
            ('"tab\\there"', "tab\there"),
            ("-dash", "-dash"),
        ],
    )
    def test_quoted_names_are_unquoted(self, key: str, name: str) -> None:
        assert flash.parse_layer_names(f"layers:\n  {key}:\n  - A\n") == (name,)

    @pytest.mark.parametrize(
        "yaml_text",
        ["", "layers: {}\n", "layout: {zmk_keyboard: adv360}\n", "other:\n  Base:\n"],
    )
    def test_document_without_layers_has_no_names(self, yaml_text: str) -> None:
        assert flash.parse_layer_names(yaml_text) == ()


class TestUnquoteYamlScalar:
    @pytest.mark.parametrize(
        ("text", "value"),
        [
            ("plain", "plain"),
            ("''", ""),
            ('""', ""),
            ("'", "'"),
            ('"', '"'),
            ("'open", "'open"),
            ('"caf\\u00e9"', "café"),
            ('"bad\\q"', "bad\\q"),
        ],
    )
    def test_scalar_is_unquoted(self, text: str, value: str) -> None:
        assert flash.unquote_yaml_scalar(text) == value


class TestLayerFileName:
    @pytest.mark.parametrize(
        ("index", "name", "file"),
        [
            (0, "Base", "00-Base.svg"),
            (10, "NumSwap", "10-NumSwap.svg"),
            (1, "Num Pad / F", "01-Num_Pad_F.svg"),
            (2, "../../etc", "02-etc.svg"),
            (3, "///", "03-layer.svg"),
            (4, "Символы", "04-layer.svg"),
            (5, "a-b_c", "05-a-b_c.svg"),
        ],
    )
    def test_name_is_safe_and_ordered(self, index: int, name: str, file: str) -> None:
        assert flash.layer_file_name(index, name) == file


class TestKeymapRenderer:
    def test_every_layer_is_drawn_with_the_pinned_tool_and_physical_layout(
        self, tmp_path: Path
    ) -> None:
        drawer = FakeKeymapDrawer()
        layout = tmp_path / "layout.dtsi"

        layers = flash.KeymapRenderer(drawer, layout).render(KEYMAP_TEXT, tmp_path)

        assert layers == EXPECTED_LAYERS
        assert drawer.parsed_sources == [KEYMAP_TEXT]
        for layer in layers:
            assert (tmp_path / layer.file).read_text(encoding="utf-8") == f"<svg>{layer.name}</svg>"
        pinned = ("uvx", "--python", "3.14", "--from", "keymap-drawer==0.23.0", "keymap")
        assert [call[:6] for call in drawer.calls] == [pinned] * 4
        assert [call[6] for call in drawer.calls] == ["parse", "draw", "draw", "draw"]
        for call, layer in zip(drawer.calls[1:], layers, strict=True):
            assert call[call.index("-d") + 1] == str(layout)
            assert call[call.index("-s") + 1] == layer.name

    @pytest.mark.parametrize(
        ("drawer", "reason"),
        [
            (FakeKeymapDrawer(failing="parse"), "keymap parse failed: ValueError: bad keymap"),
            (FakeKeymapDrawer(failing="draw"), "keymap draw failed: ValueError: bad keymap"),
            (FakeKeymapDrawer(silent="draw"), "wrote no 00-Base.svg"),
            (FakeKeymapDrawer("layout: {}\nlayers: {}\n"), "found no layers"),
            (FakeKeymapDrawer(raises=flash.CommandError("cannot run uvx")), "cannot run uvx"),
        ],
        ids=["parse-fails", "draw-fails", "no-svg", "no-layers", "runner-fails"],
    )
    def test_failures_are_render_errors(
        self, tmp_path: Path, drawer: FakeKeymapDrawer, reason: str
    ) -> None:
        renderer = flash.KeymapRenderer(drawer, tmp_path / "layout.dtsi")

        with pytest.raises(flash.RenderError, match=reason):
            renderer.render(KEYMAP_TEXT, tmp_path)

    def test_parse_output_that_is_not_utf8_is_a_render_error_before_any_draw(
        self, tmp_path: Path
    ) -> None:
        drawer = FakeKeymapDrawer(b"layers:\n  Base: [\xff]\n")
        renderer = flash.KeymapRenderer(drawer, tmp_path / "layout.dtsi")

        with pytest.raises(flash.RenderError, match="not UTF-8"):
            renderer.render(KEYMAP_TEXT, tmp_path)

        assert [call[6] for call in drawer.calls] == ["parse"]
        assert list(tmp_path.iterdir()) == []


class TestXdgPaths:
    home = Path("/home/u")

    @pytest.mark.parametrize(
        ("value", "base"),
        [
            (None, "/home/u/.local/state"),
            ("", "/home/u/.local/state"),
            ("relative/dir", "/home/u/.local/state"),
            ("~/state", "/home/u/.local/state"),
            ("/custom/state", "/custom/state"),
        ],
    )
    def test_state_file_location(self, value: str | None, base: str) -> None:
        env = {} if value is None else {"XDG_STATE_HOME": value}

        assert flash.state_file_path(env, self.home) == Path(base) / "keyboard" / "adv360.json"

    @pytest.mark.parametrize(
        ("value", "base"),
        [
            (None, "/home/u/.local/share"),
            ("", "/home/u/.local/share"),
            ("relative/dir", "/home/u/.local/share"),
            ("/custom/data", "/custom/data"),
        ],
    )
    def test_renders_location(self, value: str | None, base: str) -> None:
        env = {} if value is None else {"XDG_DATA_HOME": value}

        assert flash.renders_root(env, self.home) == Path(base) / "keyboard" / "adv360"


def state_document(tmp_path: Path) -> flash.StateDocument:
    return flash.build_state(
        firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2"),
        flash.Keymap(SHA, "git", KEYMAP_TEXT),
        tmp_path / SHA,
        EXPECTED_LAYERS[:2],
        FLASHED_AT,
    )


class TestState:
    def test_document_records_the_flash_in_utc(self, tmp_path: Path) -> None:
        assert state_document(tmp_path) == {
            "sha": SHA,
            "firmware": f"{NEWER}-{SHA}-left.uf2",
            "flashed_at": "2026-03-03T22:06:07Z",
            "keymap_source": "git",
            "renders_dir": str(tmp_path / SHA),
            "layers": [
                {"index": 0, "name": "Base", "file": "00-Base.svg"},
                {"index": 1, "name": "Num Pad / F", "file": "01-Num_Pad_F.svg"},
            ],
        }

    def test_written_document_reads_back_and_leaves_no_temporary(self, tmp_path: Path) -> None:
        path = tmp_path / "deep" / "keyboard" / "adv360.json"
        document = state_document(tmp_path)

        flash.write_state(path, document)

        assert json.loads(path.read_text(encoding="utf-8")) == document
        assert list(path.parent.iterdir()) == [path]

    def test_existing_record_is_replaced(self, tmp_path: Path) -> None:
        path = tmp_path / "adv360.json"
        path.write_text("x" * 10_000, encoding="utf-8")
        document = state_document(tmp_path)

        flash.write_state(path, document)

        assert json.loads(path.read_text(encoding="utf-8")) == document

    @pytest.mark.parametrize("failing", ["fsync", "replace"])
    def test_failed_write_leaves_the_old_record_and_no_temporary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
    ) -> None:
        path = tmp_path / "state" / "adv360.json"
        path.parent.mkdir()
        path.write_text("previous", encoding="utf-8")

        def refuse(*_: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(os, failing, refuse)

        with pytest.raises(OSError, match="disk full"):
            flash.write_state(path, state_document(tmp_path))

        assert path.read_text(encoding="utf-8") == "previous"
        assert list(path.parent.iterdir()) == [path]


class TestRenderDirectories:
    def test_each_staging_directory_is_new_and_inside_the_root(self, tmp_path: Path) -> None:
        root = tmp_path / "data" / "adv360"

        first = flash.stage_renders_dir(root, SHA)
        second = flash.stage_renders_dir(root, SHA)

        assert first != second
        assert {first.parent, second.parent} == {root}
        assert stat.S_ISDIR(first.stat().st_mode)
        assert not (root / SHA).exists()

    @pytest.mark.parametrize("previous", [False, True], ids=["first-flash", "same-sha-again"])
    def test_promotion_replaces_the_commit_directory(self, tmp_path: Path, previous: bool) -> None:
        if previous:
            touch(tmp_path / SHA / "stale.svg")
            touch(tmp_path / SHA / "sub" / "stale.svg")
        staging = flash.stage_renders_dir(tmp_path, SHA)
        touch(staging / "00-Base.svg", b"new")

        destination = flash.promote_renders(staging, tmp_path, SHA)

        assert destination == tmp_path / SHA
        assert list(tmp_path.iterdir()) == [destination]
        assert list(destination.iterdir()) == [destination / "00-Base.svg"]


class TestListUf2Volumes:
    def test_only_volumes_holding_the_info_file_are_drives(self, tmp_path: Path) -> None:
        touch(tmp_path / "ADV360PRO" / "INFO_UF2.TXT")
        touch(tmp_path / "Backup" / "notes.txt")
        (tmp_path / "Odd" / "INFO_UF2.TXT").mkdir(parents=True)
        touch(tmp_path / "loose-file")

        assert flash.list_uf2_volumes(tmp_path) == frozenset({tmp_path / "ADV360PRO"})

    def test_missing_root_has_no_drives(self, tmp_path: Path) -> None:
        assert flash.list_uf2_volumes(tmp_path / "Volumes") == frozenset()


class TestDriveWatcher:
    def test_current_reports_what_is_mounted(self) -> None:
        watcher = watcher_over(ScriptedVolumes({"A"}), FakeClock())

        assert watcher.current() == frozenset({Path("/fake/A")})

    def test_drive_that_appears_beside_the_baseline_is_returned(self) -> None:
        watcher = watcher_over(ScriptedVolumes({"OLD"}, {"OLD"}, {"OLD", "NEW"}), FakeClock())

        assert watcher.wait_for_new(frozenset({Path("/fake/OLD")}), 10.0) == Path("/fake/NEW")

    def test_baseline_drive_is_never_taken_and_the_wait_times_out(self) -> None:
        clock = FakeClock()
        watcher = watcher_over(ScriptedVolumes({"OLD"}), clock)

        with pytest.raises(flash.DriveTimeoutError, match="within 3 s"):
            watcher.wait_for_new(frozenset({Path("/fake/OLD")}), 3.0)

        assert clock.now == 1003.0

    def test_baseline_drive_that_reappears_counts_as_new(self) -> None:
        baseline = frozenset({Path("/fake/HALF")})
        watcher = watcher_over(ScriptedVolumes({"HALF"}, set(), {"HALF"}), FakeClock())

        assert watcher.wait_for_new(baseline, 10.0) == Path("/fake/HALF")

    @pytest.mark.parametrize(("empty_polls", "found"), [(3, True), (4, False)])
    def test_timeout_boundary(self, empty_polls: int, found: bool) -> None:
        empty: list[set[str]] = [set() for _ in range(empty_polls)]
        watcher = watcher_over(ScriptedVolumes(*empty, {"NEW"}), FakeClock())

        if found:
            assert watcher.wait_for_new(frozenset(), 3.0) == Path("/fake/NEW")
        else:
            with pytest.raises(flash.DriveTimeoutError):
                watcher.wait_for_new(frozenset(), 3.0)

    def test_two_drives_at_once_are_refused(self) -> None:
        watcher = watcher_over(ScriptedVolumes({"A", "B"}), FakeClock())

        with pytest.raises(flash.FlashError, match="/fake/A, /fake/B"):
            watcher.wait_for_new(frozenset(), 10.0)

    def test_wait_until_gone_succeeds_once_the_drive_unmounts(self) -> None:
        watcher = watcher_over(ScriptedVolumes({"A"}, {"A"}, {"OTHER"}), FakeClock())

        assert watcher.wait_until_gone(Path("/fake/A"), 5.0) is True

    def test_wait_until_gone_gives_up_at_the_timeout(self) -> None:
        clock = FakeClock()
        watcher = watcher_over(ScriptedVolumes({"A"}), clock)

        assert watcher.wait_until_gone(Path("/fake/A"), 5.0) is False
        assert clock.now == 1005.0


class UnreliableDrive:
    """Wraps the real destination file so that writes can be short or fail partway."""

    def __init__(self, real: IO[bytes], *, chunk: int, capacity: int) -> None:
        self.__real = real
        self.__chunk = chunk
        self.__capacity = capacity
        self.__written = 0

    def __enter__(self) -> "UnreliableDrive":
        return self

    def __exit__(self, *_: object) -> None:
        self.__real.close()

    def write(self, data: memoryview) -> int:
        if self.__written >= self.__capacity:
            raise OSError("device not configured")
        count = self.__real.write(data[: min(self.__chunk, self.__capacity - self.__written)])
        self.__written += count
        return count

    def fileno(self) -> int:
        return self.__real.fileno()


def make_drive_unreliable(
    monkeypatch: pytest.MonkeyPatch, target: Path, *, chunk: int, capacity: int
) -> None:
    real_open = Path.open

    def open_on_drive(
        path: Path, mode: str = "r", buffering: int = -1
    ) -> "UnreliableDrive | IO[str] | IO[bytes]":
        opened = real_open(path, mode, buffering)
        if path != target or mode != "wb":
            return opened
        return UnreliableDrive(opened, chunk=chunk, capacity=capacity)

    monkeypatch.setattr(Path, "open", open_on_drive)


def refuse_fsync_once(monkeypatch: pytest.MonkeyPatch) -> None:
    real_fsync = os.fsync
    failures = [OSError("input/output error")]

    def fsync(descriptor: int) -> None:
        if failures:
            raise failures.pop()
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)


class TestCopyFirmware:
    image = bytes(range(256)) * 1200

    def arrange(self, tmp_path: Path) -> tuple[Path, Path]:
        source = touch(tmp_path / f"{NEWER}-{SHA}-left.uf2", self.image)
        volume = tmp_path / "ADV360PRO"
        volume.mkdir()
        return source, volume

    def test_image_is_copied_unchanged_under_its_name(self, tmp_path: Path) -> None:
        source, volume = self.arrange(tmp_path)
        asked: list[Path] = []

        flash.copy_firmware(source, volume, lambda drive: asked.append(drive) is None)

        assert (volume / source.name).read_bytes() == self.image
        assert asked == []

    def test_unreadable_source_is_an_error_and_nothing_is_written(self, tmp_path: Path) -> None:
        volume = tmp_path / "ADV360PRO"
        volume.mkdir()

        with pytest.raises(flash.FlashError, match="cannot read"):
            flash.copy_firmware(tmp_path / "absent.uf2", volume, lambda _: True)

        assert list(volume.iterdir()) == []

    def test_drive_that_cannot_be_opened_is_an_error_even_if_gone(self, tmp_path: Path) -> None:
        source, volume = self.arrange(tmp_path)
        volume.rmdir()

        with pytest.raises(flash.FlashError, match="copying"):
            flash.copy_firmware(source, volume, lambda _: True)

    @pytest.mark.parametrize("gone", [True, False])
    def test_error_before_the_whole_image_is_written_is_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: bool
    ) -> None:
        source, volume = self.arrange(tmp_path)
        make_drive_unreliable(
            monkeypatch, volume / source.name, chunk=4096, capacity=len(self.image) - 1
        )

        with pytest.raises(flash.FlashError, match="device not configured"):
            flash.copy_firmware(source, volume, lambda _: gone)

    def test_short_writes_are_continued_until_the_image_is_complete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, volume = self.arrange(tmp_path)
        make_drive_unreliable(
            monkeypatch, volume / source.name, chunk=1000, capacity=len(self.image)
        )

        flash.copy_firmware(source, volume, lambda _: False)

        assert (volume / source.name).read_bytes() == self.image

    def test_sync_error_after_a_full_write_succeeds_when_the_drive_left(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, volume = self.arrange(tmp_path)
        refuse_fsync_once(monkeypatch)
        asked: list[Path] = []

        flash.copy_firmware(source, volume, lambda drive: asked.append(drive) is None)

        assert asked == [volume]

    def test_sync_error_with_the_drive_still_there_is_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, volume = self.arrange(tmp_path)
        refuse_fsync_once(monkeypatch)

        with pytest.raises(flash.FlashError, match="input/output error"):
            flash.copy_firmware(source, volume, lambda _: False)


class TestFlasher:
    def test_record_and_renders_appear_only_after_the_image_is_on_the_drive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        left, _ = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path)
        real_fsync = os.fsync
        seen_at_sync: list[tuple[bool, bool]] = []

        def observing_fsync(descriptor: int) -> None:
            seen_at_sync.append((rig.state_file.exists(), (rig.renders / SHA).exists()))
            real_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", observing_fsync)

        rig.flash(left)

        assert seen_at_sync[0] == (False, False)
        assert rig.state_file.exists()

    def test_left_half_is_flashed_then_recorded_with_its_renders(self, tmp_path: Path) -> None:
        left, _ = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path)

        status = rig.flash(left)

        assert status == 0
        assert rig.bootloader.received == [(left.name, b"LEFT IMAGE")]
        assert json.loads(rig.state_file.read_text(encoding="utf-8")) == {
            "sha": SHA,
            "firmware": left.name,
            "flashed_at": "2026-03-03T22:06:07Z",
            "keymap_source": "snapshot",
            "renders_dir": str(rig.renders / SHA),
            "layers": [
                {"index": layer.index, "name": layer.name, "file": layer.file}
                for layer in EXPECTED_LAYERS
            ],
        }
        assert rig.render_entries() == [SHA]
        assert sorted(path.name for path in (rig.renders / SHA).iterdir()) == [
            layer.file for layer in EXPECTED_LAYERS
        ]
        assert f"Recorded keymap {SHA}" in rig.out.getvalue()

    def test_keymap_from_git_is_rendered_and_marked_as_such(self, tmp_path: Path) -> None:
        left = touch(tmp_path / f"{NEWER}-{SHA}-left.uf2")
        rig = make_rig(tmp_path, history=FakeHistory("from git"))

        assert rig.flash(left) == 0

        assert rig.drawer.parsed_sources == ["from git"]
        assert json.loads(rig.state_file.read_text(encoding="utf-8"))["keymap_source"] == "git"

    @pytest.mark.parametrize(
        ("sha", "drawer", "reason"),
        [
            ("xxxxxx", FakeKeymapDrawer(), "carries no commit"),
            ("9999999", FakeKeymapDrawer(), "git fetch origin failed: offline"),
            (SHA, FakeKeymapDrawer(failing="draw"), "rendering failed: keymap draw failed"),
            (SHA, FakeKeymapDrawer(silent="parse"), "rendering failed"),
        ],
        ids=["no-commit", "no-source", "draw-fails", "parse-writes-nothing"],
    )
    def test_unrecordable_keymap_still_flashes_and_says_why(
        self, tmp_path: Path, sha: str, drawer: FakeKeymapDrawer, reason: str
    ) -> None:
        build_with_snapshot(tmp_path / "firmware")
        left = touch(tmp_path / "firmware" / f"{NEWER}-{sha}-left.uf2", b"IMAGE")
        rig = make_rig(tmp_path, drawer=drawer)

        status = rig.flash(left)

        assert status == 0
        assert rig.bootloader.received == [(left.name, b"IMAGE")]
        assert not rig.state_file.exists()
        assert rig.render_entries() == []
        assert "The flashed keymap was not recorded" in rig.out.getvalue()
        assert reason in rig.out.getvalue()

    def test_snapshot_that_is_not_text_still_flashes(self, tmp_path: Path) -> None:
        left = touch(tmp_path / f"{NEWER}-{SHA}-left.uf2", b"IMAGE")
        firmware_at(left).snapshot_path.write_bytes(b"\xff\xfe\x00 damaged")
        rig = make_rig(tmp_path)

        status = rig.flash(left)

        assert status == 0
        assert rig.bootloader.received == [(left.name, b"IMAGE")]
        assert not rig.state_file.exists()

    def test_uncreatable_renders_directory_still_flashes(self, tmp_path: Path) -> None:
        left, _ = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, renders=touch(tmp_path / "occupied") / "renders")

        assert rig.flash(left) == 0

        assert rig.bootloader.received == [(left.name, b"LEFT IMAGE")]
        assert not rig.state_file.exists()
        assert "cannot create" in rig.out.getvalue()

    def test_failed_recording_reports_failure_but_still_flashes_the_right_half(
        self, tmp_path: Path
    ) -> None:
        left, right = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, state_file=touch(tmp_path / "occupied") / "adv360.json")

        status = rig.flash(left, right)

        assert status == 1
        assert [name for name, _ in rig.bootloader.received] == [left.name, right.name]
        assert "recording the keymap failed" in rig.out.getvalue()

    def test_drive_timeout_stops_without_recording_or_leftovers(self, tmp_path: Path) -> None:
        left, right = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, connects=False)
        rig.state_file.parent.mkdir(parents=True)
        rig.state_file.write_text("previous", encoding="utf-8")

        status = rig.flash(left, right)

        assert status == 1
        assert rig.render_entries() == []
        assert rig.state_file.read_text(encoding="utf-8") == "previous"
        assert "error: no bootloader drive appeared within 10 s" in rig.out.getvalue()
        assert "Mod+macro3" not in rig.out.getvalue()

    def test_failed_copy_keeps_the_previous_renders_and_record(self, tmp_path: Path) -> None:
        left, _ = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path)
        (tmp_path / "volumes" / "ADV360PRO").rmdir()
        previous = touch(rig.renders / SHA / "old.svg")

        status = rig.flash(left)

        assert status == 1
        assert "error: copying" in rig.out.getvalue()
        assert not rig.state_file.exists()
        assert rig.render_entries() == [SHA]
        assert list(previous.parent.iterdir()) == [previous]

    def test_two_drives_at_once_stop_the_flash(self, tmp_path: Path) -> None:
        left, _ = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, drives=("ADV360PRO", "OTHERBOARD"))

        status = rig.flash(left)

        assert status == 1
        assert "several bootloader drives" in rig.out.getvalue()
        assert rig.bootloader.received == []
        assert rig.render_entries() == []

    def test_drive_vanishing_during_sync_counts_as_flashed_and_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        left, _ = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path)
        refuse_fsync_once(monkeypatch)

        status = rig.flash(left)

        assert status == 0
        assert rig.bootloader.received == [(left.name, b"LEFT IMAGE")]
        assert rig.state_file.exists()

    def test_both_halves_go_left_first_with_a_power_cycle_between(self, tmp_path: Path) -> None:
        left, right = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path)

        status = rig.flash(left, right)

        assert status == 0
        assert rig.bootloader.received == [
            (left.name, b"LEFT IMAGE"),
            (right.name, b"RIGHT IMAGE"),
        ]
        output = rig.out.getvalue()
        assert output.count(flash.POWER_CYCLE_HINT) == 1
        assert (
            output.index("Mod+macro1")
            < output.index("Flashed the left half")
            < output.index(flash.POWER_CYCLE_HINT)
            < output.index("Mod+macro3")
            < output.index("Flashed the right half")
        )
        assert json.loads(rig.state_file.read_text(encoding="utf-8"))["firmware"] == left.name

    def test_right_half_alone_is_never_rendered_or_recorded(self, tmp_path: Path) -> None:
        _, right = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, history=FakeHistory(KEYMAP_TEXT))

        status = rig.flash(right)

        assert status == 0
        assert rig.bootloader.received == [(right.name, b"RIGHT IMAGE")]
        assert (rig.drawer.calls, rig.history.asked) == ([], [])
        assert not rig.state_file.exists()
        assert flash.POWER_CYCLE_HINT not in rig.out.getvalue()

    def test_drive_that_stays_mounted_is_warned_about(self, tmp_path: Path) -> None:
        _, right = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, reboots=False)

        assert rig.flash(right) == 0

        assert "is still mounted" in rig.out.getvalue()

    def test_drives_mounted_beforehand_are_named_and_left_alone(self, tmp_path: Path) -> None:
        _, right = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, already_mounted=("STALE",))

        assert rig.flash(right) == 0

        stale = tmp_path / "volumes" / "STALE"
        assert f"Ignoring UF2 drives that were already mounted: {stale}" in rig.out.getvalue()
        assert rig.bootloader.received == [(right.name, b"RIGHT IMAGE")]

    def test_interrupted_rendering_removes_the_staging_directory(self, tmp_path: Path) -> None:
        left, _ = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, drawer=FakeKeymapDrawer(raises=KeyboardInterrupt()))

        with pytest.raises(KeyboardInterrupt):
            rig.flash(left)

        assert rig.render_entries() == []
        assert rig.bootloader.received == []


PREVIOUS_RECORD = json.dumps({"sha": SHA, "firmware": f"{OLDER}-{SHA}-left.uf2"}) + "\n"


def seed_previous_record(rig: Rig) -> Path:
    rig.state_file.parent.mkdir(parents=True)
    rig.state_file.write_text(PREVIOUS_RECORD, encoding="utf-8")
    return touch(rig.renders / SHA / "00-Base.svg", b"<svg>previous</svg>")


def assert_previous_renders_untouched(rig: Rig, previous_svg: Path) -> None:
    assert rig.render_entries() == [SHA]
    assert list(previous_svg.parent.iterdir()) == [previous_svg]
    assert previous_svg.read_bytes() == b"<svg>previous</svg>"


def refuse_replace(monkeypatch: pytest.MonkeyPatch, *, times: int) -> None:
    real_replace = os.replace
    failures = [OSError("disk full") for _ in range(times)]

    def replace(source: str, destination: Path) -> None:
        if failures:
            raise failures.pop()
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace)


@dataclass(frozen=True)
class Unrecordable:
    """A left half whose keymap cannot be recorded; `reason` may name {name} and {snapshot}."""

    reason: str
    sha: str = SHA
    snapshot: bytes | None = KEYMAP_TEXT.encode()
    yaml_text: str | bytes = DRAWER_YAML
    failing: str | None = None

    def arrange(self, tmp_path: Path) -> tuple[Path, Rig, str]:
        left = touch(tmp_path / "firmware" / f"{NEWER}-{self.sha}-left.uf2", b"LEFT IMAGE")
        snapshot = firmware_at(left).snapshot_path
        if self.snapshot is not None:
            snapshot.write_bytes(self.snapshot)
        rig = make_rig(tmp_path, drawer=FakeKeymapDrawer(self.yaml_text, failing=self.failing))
        return left, rig, self.reason.format(name=left.name, snapshot=snapshot)


UNRECORDABLE = [
    pytest.param(
        Unrecordable("{name} carries no commit (xxxxxx: built outside git)", sha="xxxxxx"),
        id="no-commit",
    ),
    pytest.param(
        Unrecordable(
            f"there is no keymap snapshot {NEWER}-{SHA}.keymap next to the firmware, "
            "and git fetch origin failed: offline",
            snapshot=None,
        ),
        id="no-keymap-source",
    ),
    pytest.param(
        Unrecordable(
            "rendering failed: keymap draw failed: ValueError: bad keymap", failing="draw"
        ),
        id="render-fails",
    ),
    pytest.param(
        Unrecordable(
            "the keymap snapshot {snapshot} is not UTF-8 text "
            "('utf-8' codec can't decode byte 0xff in position 0: invalid start byte)",
            snapshot=b"\xff damaged",
        ),
        id="snapshot-not-utf8",
    ),
    pytest.param(
        Unrecordable(
            "rendering failed: keymap parse wrote text that is not UTF-8 "
            "('utf-8' codec can't decode byte 0xff in position 0: invalid start byte)",
            yaml_text=b"\xff",
        ),
        id="parse-output-not-utf8",
    ),
]


class TestFlasherWithAPreviousRecord:
    @pytest.mark.parametrize("case", UNRECORDABLE)
    def test_unrecordable_left_flash_marks_the_keymap_unknown(
        self, tmp_path: Path, case: Unrecordable
    ) -> None:
        left, rig, reason = case.arrange(tmp_path)
        previous_svg = seed_previous_record(rig)

        status = rig.flash(left)

        assert status == 0
        assert rig.bootloader.received == [(left.name, b"LEFT IMAGE")]
        assert json.loads(rig.state_file.read_text(encoding="utf-8")) == {
            "sha": None,
            "firmware": left.name,
            "flashed_at": "2026-03-03T22:06:07Z",
            "reason": reason,
        }
        assert list(rig.state_file.parent.iterdir()) == [rig.state_file]
        assert_previous_renders_untouched(rig, previous_svg)
        assert f"Marked the keymap in {rig.state_file} as unknown." in rig.out.getvalue()

    def test_right_half_flashed_after_an_unknown_left_leaves_the_record_naming_the_left(
        self, tmp_path: Path
    ) -> None:
        left, right = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, drawer=FakeKeymapDrawer(failing="draw"))
        seed_previous_record(rig)

        status = rig.flash(left, right)

        assert status == 0
        record = json.loads(rig.state_file.read_text(encoding="utf-8"))
        assert (record["sha"], record["firmware"]) == (None, left.name)
        assert rig.out.getvalue().count("as unknown") == 1

    @pytest.mark.parametrize("fault", ["drive-timeout", "copy-fails"])
    def test_unrecordable_left_that_is_not_flashed_keeps_the_previous_record(
        self, tmp_path: Path, fault: str
    ) -> None:
        left = touch(tmp_path / f"{NEWER}-xxxxxx-left.uf2", b"LEFT IMAGE")
        rig = make_rig(tmp_path, connects=fault != "drive-timeout")
        previous_svg = seed_previous_record(rig)
        if fault == "copy-fails":
            (tmp_path / "volumes" / "ADV360PRO").rmdir()

        status = rig.flash(left)

        assert status == 1
        assert rig.state_file.read_text(encoding="utf-8") == PREVIOUS_RECORD
        assert_previous_renders_untouched(rig, previous_svg)
        assert "unknown" not in rig.out.getvalue()

    @pytest.mark.parametrize("obstacle", ["write-fails", "read-only-directory"])
    def test_record_that_cannot_be_marked_unknown_is_reported_and_flashing_goes_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, obstacle: str
    ) -> None:
        left, right = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path, drawer=FakeKeymapDrawer(failing="draw"))
        seed_previous_record(rig)
        if obstacle == "write-fails":
            refuse_replace(monkeypatch, times=1)
        else:
            rig.state_file.parent.chmod(0o500)

        try:
            status = rig.flash(left, right)
        finally:
            rig.state_file.parent.chmod(0o700)

        assert status == 1
        assert [name for name, _ in rig.bootloader.received] == [left.name, right.name]
        assert rig.state_file.read_text(encoding="utf-8") == PREVIOUS_RECORD
        assert list(rig.state_file.parent.iterdir()) == [rig.state_file]
        output = rig.out.getvalue()
        assert (
            f"warning: {rig.state_file} still names the previous keymap; marking it unknown failed: "
            in output
        )
        assert "as unknown" not in output

    @pytest.mark.parametrize("half_sha", [SHA, "xxxxxx"], ids=["with-commit", "without-commit"])
    def test_right_half_only_leaves_the_previous_record_alone(
        self, tmp_path: Path, half_sha: str
    ) -> None:
        right = touch(tmp_path / f"{NEWER}-{half_sha}-right.uf2", b"RIGHT IMAGE")
        rig = make_rig(tmp_path)
        previous_svg = seed_previous_record(rig)

        status = rig.flash(right)

        assert status == 0
        assert rig.state_file.read_text(encoding="utf-8") == PREVIOUS_RECORD
        assert_previous_renders_untouched(rig, previous_svg)
        assert "not recorded" not in rig.out.getvalue()

    @pytest.mark.parametrize("step", ["promoting-renders", "writing-state"])
    def test_failure_to_record_a_flashed_keymap_marks_it_unknown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
    ) -> None:
        left, _ = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path)
        seed_previous_record(rig)

        def refuse_promotion(staging: Path, root: Path, sha: str) -> Path:
            raise OSError("disk full")

        if step == "promoting-renders":
            monkeypatch.setattr(flash, "promote_renders", refuse_promotion)
        else:
            refuse_replace(monkeypatch, times=1)

        status = rig.flash(left)

        assert status == 1
        assert rig.bootloader.received == [(left.name, b"LEFT IMAGE")]
        assert json.loads(rig.state_file.read_text(encoding="utf-8")) == {
            "sha": None,
            "firmware": left.name,
            "flashed_at": "2026-03-03T22:06:07Z",
            "reason": "recording the keymap failed: disk full",
        }
        assert list(rig.state_file.parent.iterdir()) == [rig.state_file]
        assert "Recorded keymap" not in rig.out.getvalue()

    def test_record_that_can_be_neither_written_nor_marked_unknown_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        left, _ = build_with_snapshot(tmp_path / "firmware")
        rig = make_rig(tmp_path)
        seed_previous_record(rig)
        refuse_replace(monkeypatch, times=2)

        status = rig.flash(left)

        assert status == 1
        assert rig.state_file.read_text(encoding="utf-8") == PREVIOUS_RECORD
        assert list(rig.state_file.parent.iterdir()) == [rig.state_file]
        assert "still names the previous keymap" in rig.out.getvalue()


class TestCommandLine:
    def test_defaults_to_the_repository_firmware_directory_and_both_halves(self) -> None:
        options = flash.parse_options([])

        assert options == flash.Options(flash.DEFAULT_FIRMWARE_DIR, None, 120.0)

    def test_explicit_arguments_are_read_and_home_is_expanded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))

        options = flash.parse_options(["~/fw.zip", "--half", "right", "--timeout", "2.5"])

        assert options == flash.Options(tmp_path / "fw.zip", "right", 2.5)

    @pytest.mark.parametrize(
        "argv",
        [["--timeout", "0"], ["--timeout", "-1"], ["--timeout", "soon"], ["--half", "middle"]],
    )
    def test_bad_arguments_exit_with_usage_error(self, argv: list[str]) -> None:
        with pytest.raises(SystemExit) as caught:
            flash.parse_options(argv)

        assert caught.value.code == 2

    @pytest.mark.parametrize("value", [None, "left", "right", "both"])
    def test_half_choice_is_passed_through(self, value: str | None) -> None:
        assert flash.parse_half_choice(value) == value

    def test_unknown_half_choice_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="unknown half"):
            flash.parse_half_choice("Left")

    def test_selection_error_exits_2_and_is_printed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        status = flash.main([str(tmp_path)])

        assert status == 2
        assert capsys.readouterr().err.startswith("error: no left and right firmware")

    def test_interrupt_while_flashing_exits_130(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = touch(tmp_path / f"{NEWER}-{SHA}-left.uf2")

        def interrupted(*_: object) -> int:
            raise KeyboardInterrupt

        monkeypatch.setattr(flash.Flasher, "flash", interrupted)

        status = flash.main([str(source)])

        assert status == 130
        assert "aborted" in capsys.readouterr().err
