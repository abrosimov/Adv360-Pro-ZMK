import zipfile
from collections.abc import Mapping
from pathlib import Path

import pytest

from adv360_flash.cli import main
from adv360_flash.firmware import (
    MAX_ZIP_MEMBER_BYTES,
    FirmwareSelectionError,
    HalfChoice,
    extract_firmware_zip,
    parse_firmware_name,
    resolve_plan,
    select_from_directory,
)

from .fakes import KEYMAP_TEXT, NEWER, OLDER, SHA, Build, firmware_at, names, touch


def write_zip(
    archive: Path, members: Mapping[str, bytes], compression: int = zipfile.ZIP_STORED
) -> Path:
    with zipfile.ZipFile(archive, "w", compression) as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
    return archive


def zip_member(archive: Path, name: str) -> zipfile.ZipInfo:
    with zipfile.ZipFile(archive) as bundle:
        return bundle.getinfo(name)


def rewrite_zip_member_headers(archive: Path, *, flag_bits: int, method: int) -> None:
    data = bytearray(archive.read_bytes())
    # The flags and method sit at different offsets in the local and central directory headers.
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = data.index(signature) + offset
        data[start : start + 4] = flag_bits.to_bytes(2, "little") + method.to_bytes(2, "little")
    archive.write_bytes(data)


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
        assert parse_firmware_name(Path(name)) is None


class TestSelectFromDirectory:
    def test_newest_pair_wins_and_is_ordered_left_first(self) -> None:
        paths = [
            Path(f"{OLDER}-aaaaaaa-left.uf2"),
            Path(f"{NEWER}-bbbbbbb-right.uf2"),
            Path(f"{OLDER}-aaaaaaa-right.uf2"),
            Path("settings-reset.uf2"),
            Path(f"{NEWER}-bbbbbbb-left.uf2"),
        ]

        plan = select_from_directory(paths, ("left", "right"))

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

        with pytest.raises(FirmwareSelectionError, match=f"has no {missing} half"):
            select_from_directory(paths, ("left", "right"))

    def test_one_half_takes_the_newest_build_that_has_it(self) -> None:
        paths = [Path(f"{OLDER}-aaaaaaa-right.uf2"), Path(f"{NEWER}-bbbbbbb-left.uf2")]

        plan = select_from_directory(paths, ("right",))

        assert names(plan) == [f"{OLDER}-aaaaaaa-right.uf2"]

    @pytest.mark.parametrize(
        "second",
        [f"{NEWER}-bbbbbbb-left.uf2", f"{NEWER}-aaaaaaa-left-clique.uf2"],
        ids=["other-commit", "other-variant"],
    )
    def test_two_builds_at_the_newest_timestamp_are_ambiguous(self, second: str) -> None:
        first = f"{NEWER}-aaaaaaa-left.uf2"

        with pytest.raises(FirmwareSelectionError, match="share the newest") as caught:
            select_from_directory([Path(first), Path(second)], ("left",))

        assert first in str(caught.value)
        assert second in str(caught.value)

    def test_shared_timestamp_among_older_builds_does_not_matter(self) -> None:
        paths = [
            Path(f"{OLDER}-aaaaaaa-left.uf2"),
            Path(f"{OLDER}-bbbbbbb-left.uf2"),
            Path(f"{NEWER}-ccccccc-left.uf2"),
        ]

        assert names(select_from_directory(paths, ("left",))) == [f"{NEWER}-ccccccc-left.uf2"]

    @pytest.mark.parametrize(
        "paths",
        [[], [Path("settings-reset.uf2"), Path("notes.txt")], [Path(f"{NEWER}-aaaaaaa-left.uf2")]],
        ids=["empty", "unrelated", "only-the-other-half"],
    )
    def test_nothing_to_flash_is_an_error(self, paths: list[Path]) -> None:
        with pytest.raises(FirmwareSelectionError, match="no right firmware"):
            select_from_directory(paths, ("right",))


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
        self, tmp_path: Path, build: Build, choice: HalfChoice | None, expected: list[str]
    ) -> None:
        plan = resolve_plan(build.left.parent, choice, tmp_path)

        assert [firmware.half for firmware in plan] == expected

    @pytest.mark.parametrize(
        ("half", "choice"), [("left", None), ("right", None), ("right", "right")]
    )
    def test_single_file_flashes_its_own_half(
        self, tmp_path: Path, half: str, choice: HalfChoice | None
    ) -> None:
        source = touch(tmp_path / f"{NEWER}-{SHA}-{half}.uf2")

        plan = resolve_plan(source, choice, tmp_path)

        assert [(firmware.path, firmware.half) for firmware in plan] == [(source, half)]

    @pytest.mark.parametrize("choice", ["right", "both"])
    def test_single_file_refuses_a_choice_it_cannot_satisfy(
        self, tmp_path: Path, choice: HalfChoice
    ) -> None:
        source = touch(tmp_path / f"{NEWER}-{SHA}-left.uf2")

        with pytest.raises(FirmwareSelectionError, match=f"left half firmware, not {choice}"):
            resolve_plan(source, choice, tmp_path)

    @pytest.mark.parametrize(
        ("name", "reason"),
        [("settings-reset.uf2", "half is unknown"), ("notes.txt", "neither a .uf2 file")],
    )
    def test_unusable_single_file_is_refused(self, tmp_path: Path, name: str, reason: str) -> None:
        source = touch(tmp_path / name)

        with pytest.raises(FirmwareSelectionError, match=reason):
            resolve_plan(source, "left", tmp_path)

    def test_missing_source_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(FirmwareSelectionError, match="does not exist"):
            resolve_plan(tmp_path / "nowhere", None, tmp_path)

    def test_artifact_zip_yields_both_halves_and_keeps_the_snapshot(self, tmp_path: Path) -> None:
        archive = write_zip(
            tmp_path / "firmware-clique.ZIP",
            {
                f"{NEWER}-{SHA}-right.uf2": b"RIGHT",
                f"{NEWER}-{SHA}-left.uf2": b"LEFT",
                f"{NEWER}-{SHA}.keymap": KEYMAP_TEXT.encode(),
            },
        )
        workdir = tmp_path / "work"
        workdir.mkdir()

        plan = resolve_plan(archive, None, workdir)

        assert [firmware.path.read_bytes() for firmware in plan] == [b"LEFT", b"RIGHT"]
        assert plan[0].snapshot_path.read_text(encoding="utf-8") == KEYMAP_TEXT


class TestExtractFirmwareZip:
    def test_members_land_flat_by_base_name_and_cannot_escape(self, tmp_path: Path) -> None:
        archive = write_zip(
            tmp_path / "artifact.zip",
            {
                "deep/er/nested.uf2": b"nested",
                "../../escaped.uf2": b"escaped",
                "/absolute/rooted.keymap": b"rooted",
                "folder.uf2/": b"",
                "readme.txt": b"skip me",
                "run.sh": b"skip me",
            },
        )
        destination = tmp_path / "a" / "b"
        destination.mkdir(parents=True)

        extract_firmware_zip(archive, destination)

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
        archive = write_zip(
            tmp_path / "artifact.zip",
            {"big.uf2": bytes(MAX_ZIP_MEMBER_BYTES)},
            zipfile.ZIP_DEFLATED,
        )

        extract_firmware_zip(archive, tmp_path)

        assert (tmp_path / "big.uf2").stat().st_size == MAX_ZIP_MEMBER_BYTES

    def test_member_over_the_size_limit_is_refused_and_not_written(self, tmp_path: Path) -> None:
        archive = write_zip(
            tmp_path / "artifact.zip",
            {"big.uf2": bytes(MAX_ZIP_MEMBER_BYTES + 1)},
            zipfile.ZIP_DEFLATED,
        )

        with pytest.raises(FirmwareSelectionError, match="too large"):
            extract_firmware_zip(archive, tmp_path)

        assert not (tmp_path / "big.uf2").exists()

    @pytest.mark.parametrize("content", [b"", b"not a zip at all"], ids=["empty", "garbage"])
    def test_file_that_is_not_a_zip_is_a_selection_error(
        self, tmp_path: Path, content: bytes
    ) -> None:
        archive = touch(tmp_path / "artifact.zip", content)

        with pytest.raises(FirmwareSelectionError, match="cannot read"):
            extract_firmware_zip(archive, tmp_path)

    @pytest.mark.parametrize(
        ("compression", "stream_offset"),
        # LZMA: past the 4-byte zip header and 5 property bytes, so the stream itself is damaged.
        [(zipfile.ZIP_DEFLATED, 0), (zipfile.ZIP_LZMA, 9)],
        ids=["deflate", "lzma"],
    )
    def test_damaged_member_data_is_a_selection_error(
        self, tmp_path: Path, compression: int, stream_offset: int
    ) -> None:
        archive = write_zip(tmp_path / "artifact.zip", {"a.uf2": b"firmware" * 512}, compression)
        member = zip_member(archive, "a.uf2")
        damaged = bytearray(archive.read_bytes())
        data_start = member.header_offset + 30 + len(member.filename) + len(member.extra)
        start = data_start + stream_offset
        damaged[start : start + 8] = b"\xff" * 8
        archive.write_bytes(damaged)

        with pytest.raises(FirmwareSelectionError, match="cannot read"):
            extract_firmware_zip(archive, tmp_path)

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
        archive = write_zip(
            tmp_path / "artifact.zip",
            {f"{NEWER}-{SHA}-right.uf2": b"RIGHT"} | {name: name.encode() for name in members},
        )
        destination = tmp_path / "work"
        destination.mkdir()
        message = (
            f"artifact.zip holds several members named {clash} ({members[0]}, {members[1]}); "
            "unpack it and pass one file"
        )

        with pytest.raises(FirmwareSelectionError) as caught:
            extract_firmware_zip(archive, destination)

        assert str(caught.value) == message
        assert list(destination.iterdir()) == []
        assert main([str(archive)]) == 2
        assert capsys.readouterr().err == f"error: {message}\n"

    def test_clashing_names_among_ignored_members_do_not_matter(self, tmp_path: Path) -> None:
        archive = write_zip(
            tmp_path / "artifact.zip",
            {"a/readme.txt": b"one", "b/readme.txt": b"two", "a.uf2": b"image"},
        )
        destination = tmp_path / "work"
        destination.mkdir()

        extract_firmware_zip(archive, destination)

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
        archive = write_zip(tmp_path / "artifact.zip", {"a.uf2": b"firmware"})
        rewrite_zip_member_headers(archive, flag_bits=flag_bits, method=method)
        member = zip_member(archive, "a.uf2")
        assert (member.flag_bits & 0x1, member.compress_type) == (flag_bits, method)

        with pytest.raises(FirmwareSelectionError, match="cannot read") as caught:
            extract_firmware_zip(archive, tmp_path)

        assert type(caught.value.__cause__) is cause
        assert not (tmp_path / "a.uf2").exists()
