import io
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import pytest

from adv360_flash import flasher as flasher_module
from adv360_flash.flasher import POWER_CYCLE_HINT, Flasher
from adv360_flash.render import KeymapRenderer

from .fakes import (
    DRAWER_YAML,
    EXPECTED_LAYERS,
    FLASHED_AT,
    FLASHED_AT_UTC,
    KEYMAP_TEXT,
    NEWER,
    OLDER,
    SHA,
    Build,
    FakeBootloader,
    FakeHistory,
    FakeKeymapDrawer,
    firmware_at,
    refuse_fsync_once,
    touch,
)


@dataclass
class Rig:
    flasher: Flasher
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
    bootloader_at: Callable[[Path], FakeBootloader] = FakeBootloader,
) -> Rig:
    renders = renders or tmp_path / "data" / "renders"
    state_file = state_file or tmp_path / "state" / "adv360.json"
    drawer = drawer or FakeKeymapDrawer()
    history = history or FakeHistory()
    out = io.StringIO()
    bootloader = bootloader_at(tmp_path / "volumes")
    flasher = Flasher(
        watcher=bootloader.watcher(),
        history=history,
        renderer=KeymapRenderer(drawer, tmp_path / "layout.dtsi"),
        renders=renders,
        state_file=state_file,
        now=lambda: FLASHED_AT,
        out=out,
    )
    return Rig(flasher, bootloader, drawer, history, renders, state_file, out)


PREVIOUS_RECORD = json.dumps({"sha": SHA, "firmware": f"{OLDER}-{SHA}-left.uf2"}) + "\n"


def seed_previous_record(rig: Rig) -> Path:
    rig.state_file.parent.mkdir(parents=True)
    rig.state_file.write_text(PREVIOUS_RECORD, encoding="utf-8")
    return touch(rig.renders / SHA / "00-Base.svg", b"<svg>previous</svg>")


def assert_previous_renders_untouched(rig: Rig, previous_svg: Path) -> None:
    assert rig.render_entries() == [SHA]
    assert list(previous_svg.parent.iterdir()) == [previous_svg]
    assert previous_svg.read_bytes() == b"<svg>previous</svg>"


def unknown_record(firmware: Path, reason: str) -> dict[str, str | None]:
    return {"sha": None, "firmware": firmware.name, "flashed_at": FLASHED_AT_UTC, "reason": reason}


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


class TestFlasher:
    def test_record_and_renders_appear_only_after_the_image_is_on_the_drive(
        self, tmp_path: Path, build: Build, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rig = make_rig(tmp_path)
        real_fsync = os.fsync
        seen_at_sync: list[tuple[bool, bool]] = []

        def observing_fsync(descriptor: int) -> None:
            seen_at_sync.append((rig.state_file.exists(), (rig.renders / SHA).exists()))
            real_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", observing_fsync)

        rig.flash(build.left)

        assert seen_at_sync[0] == (False, False)
        assert rig.state_file.exists()

    def test_left_half_is_flashed_then_recorded_with_its_renders(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path)

        status = rig.flash(build.left)

        assert status == 0
        assert rig.bootloader.received == [(build.left.name, b"LEFT IMAGE")]
        assert json.loads(rig.state_file.read_text(encoding="utf-8")) == {
            "sha": SHA,
            "firmware": build.left.name,
            "flashed_at": FLASHED_AT_UTC,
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

    @pytest.mark.parametrize("case", UNRECORDABLE)
    def test_unrecordable_keymap_still_flashes_and_says_why(
        self, tmp_path: Path, case: Unrecordable
    ) -> None:
        left, rig, reason = case.arrange(tmp_path)

        status = rig.flash(left)

        assert status == 0
        assert rig.bootloader.received == [(left.name, b"LEFT IMAGE")]
        assert not rig.state_file.exists()
        assert rig.render_entries() == []
        assert f"The flashed keymap was not recorded: {reason}." in rig.out.getvalue()

    def test_parse_that_writes_nothing_still_flashes_and_says_why(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path, drawer=FakeKeymapDrawer(silent="parse"))

        status = rig.flash(build.left)

        assert status == 0
        assert rig.bootloader.received == [(build.left.name, b"LEFT IMAGE")]
        assert not rig.state_file.exists()
        assert rig.render_entries() == []
        assert "The flashed keymap was not recorded: rendering failed: " in rig.out.getvalue()

    def test_uncreatable_renders_directory_still_flashes(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path, renders=touch(tmp_path / "occupied") / "renders")

        assert rig.flash(build.left) == 0

        assert rig.bootloader.received == [(build.left.name, b"LEFT IMAGE")]
        assert not rig.state_file.exists()
        assert "cannot create" in rig.out.getvalue()

    def test_failed_recording_reports_failure_but_still_flashes_the_right_half(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path, state_file=touch(tmp_path / "occupied") / "adv360.json")

        status = rig.flash(build.left, build.right)

        assert status == 1
        assert [name for name, _ in rig.bootloader.received] == [build.left.name, build.right.name]
        assert "recording the keymap failed" in rig.out.getvalue()

    def test_drive_timeout_stops_without_recording_or_leftovers(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path, bootloader_at=partial(FakeBootloader, connects=False))
        rig.state_file.parent.mkdir(parents=True)
        rig.state_file.write_text("previous", encoding="utf-8")

        status = rig.flash(build.left, build.right)

        assert status == 1
        assert rig.render_entries() == []
        assert rig.state_file.read_text(encoding="utf-8") == "previous"
        assert "error: no bootloader drive appeared within 10 s" in rig.out.getvalue()
        assert "Mod+macro3" not in rig.out.getvalue()

    def test_failed_copy_keeps_the_previous_renders_and_record(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path)
        (tmp_path / "volumes" / "ADV360PRO").rmdir()
        previous = touch(rig.renders / SHA / "old.svg")

        status = rig.flash(build.left)

        assert status == 1
        assert "error: copying" in rig.out.getvalue()
        assert not rig.state_file.exists()
        assert rig.render_entries() == [SHA]
        assert list(previous.parent.iterdir()) == [previous]

    def test_two_drives_at_once_stop_the_flash(self, tmp_path: Path, build: Build) -> None:
        two_drives = partial(FakeBootloader, drives=("ADV360PRO", "OTHERBOARD"))
        rig = make_rig(tmp_path, bootloader_at=two_drives)

        status = rig.flash(build.left)

        assert status == 1
        assert "several bootloader drives" in rig.out.getvalue()
        assert rig.bootloader.received == []
        assert rig.render_entries() == []

    def test_drive_vanishing_during_sync_counts_as_flashed_and_recorded(
        self, tmp_path: Path, build: Build, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rig = make_rig(tmp_path)
        refuse_fsync_once(monkeypatch)

        status = rig.flash(build.left)

        assert status == 0
        assert rig.bootloader.received == [(build.left.name, b"LEFT IMAGE")]
        assert rig.state_file.exists()

    def test_both_halves_go_left_first_with_a_power_cycle_between(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path)

        status = rig.flash(build.left, build.right)

        assert status == 0
        assert rig.bootloader.received == [
            (build.left.name, b"LEFT IMAGE"),
            (build.right.name, b"RIGHT IMAGE"),
        ]
        output = rig.out.getvalue()
        assert output.count(POWER_CYCLE_HINT) == 1
        assert (
            output.index("Mod+macro1")
            < output.index("Flashed the left half")
            < output.index(POWER_CYCLE_HINT)
            < output.index("Mod+macro3")
            < output.index("Flashed the right half")
        )
        record = json.loads(rig.state_file.read_text(encoding="utf-8"))
        assert record["firmware"] == build.left.name

    def test_right_half_alone_is_never_rendered_or_recorded(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path, history=FakeHistory(KEYMAP_TEXT))

        status = rig.flash(build.right)

        assert status == 0
        assert rig.bootloader.received == [(build.right.name, b"RIGHT IMAGE")]
        assert (rig.drawer.calls, rig.history.asked) == ([], [])
        assert not rig.state_file.exists()
        assert POWER_CYCLE_HINT not in rig.out.getvalue()

    def test_drive_that_stays_mounted_is_warned_about(self, tmp_path: Path, build: Build) -> None:
        rig = make_rig(tmp_path, bootloader_at=partial(FakeBootloader, reboots=False))

        assert rig.flash(build.right) == 0

        assert "is still mounted" in rig.out.getvalue()

    def test_drives_mounted_beforehand_are_named_and_left_alone(
        self, tmp_path: Path, build: Build
    ) -> None:
        stale_drive = partial(FakeBootloader, already_mounted=("STALE",))
        rig = make_rig(tmp_path, bootloader_at=stale_drive)

        assert rig.flash(build.right) == 0

        stale = tmp_path / "volumes" / "STALE"
        assert f"Ignoring UF2 drives that were already mounted: {stale}" in rig.out.getvalue()
        assert rig.bootloader.received == [(build.right.name, b"RIGHT IMAGE")]

    def test_interrupted_rendering_removes_the_staging_directory(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path, drawer=FakeKeymapDrawer(raises=KeyboardInterrupt()))

        with pytest.raises(KeyboardInterrupt):
            rig.flash(build.left)

        assert rig.render_entries() == []
        assert rig.bootloader.received == []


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
        assert json.loads(rig.state_file.read_text(encoding="utf-8")) == unknown_record(
            left, reason
        )
        assert list(rig.state_file.parent.iterdir()) == [rig.state_file]
        assert_previous_renders_untouched(rig, previous_svg)
        assert f"Marked the keymap in {rig.state_file} as unknown." in rig.out.getvalue()

    def test_right_half_flashed_after_an_unknown_left_leaves_the_record_naming_the_left(
        self, tmp_path: Path, build: Build
    ) -> None:
        rig = make_rig(tmp_path, drawer=FakeKeymapDrawer(failing="draw"))
        seed_previous_record(rig)

        status = rig.flash(build.left, build.right)

        assert status == 0
        record = json.loads(rig.state_file.read_text(encoding="utf-8"))
        assert (record["sha"], record["firmware"]) == (None, build.left.name)
        assert rig.out.getvalue().count("as unknown") == 1

    @pytest.mark.parametrize("fault", ["drive-timeout", "copy-fails"])
    def test_unrecordable_left_that_is_not_flashed_keeps_the_previous_record(
        self, tmp_path: Path, fault: str
    ) -> None:
        left = touch(tmp_path / f"{NEWER}-xxxxxx-left.uf2", b"LEFT IMAGE")
        bootloader = partial(FakeBootloader, connects=fault != "drive-timeout")
        rig = make_rig(tmp_path, bootloader_at=bootloader)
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
        self, tmp_path: Path, build: Build, monkeypatch: pytest.MonkeyPatch, obstacle: str
    ) -> None:
        rig = make_rig(tmp_path, drawer=FakeKeymapDrawer(failing="draw"))
        seed_previous_record(rig)
        if obstacle == "write-fails":
            refuse_replace(monkeypatch, times=1)
        else:
            rig.state_file.parent.chmod(0o500)

        try:
            status = rig.flash(build.left, build.right)
        finally:
            rig.state_file.parent.chmod(0o700)

        assert status == 1
        assert [name for name, _ in rig.bootloader.received] == [build.left.name, build.right.name]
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
        self, tmp_path: Path, build: Build, monkeypatch: pytest.MonkeyPatch, step: str
    ) -> None:
        rig = make_rig(tmp_path)
        seed_previous_record(rig)

        def refuse_promotion(staging: Path, root: Path, sha: str) -> Path:
            raise OSError("disk full")

        if step == "promoting-renders":
            monkeypatch.setattr(flasher_module, "promote_renders", refuse_promotion)
        else:
            refuse_replace(monkeypatch, times=1)

        status = rig.flash(build.left)

        assert status == 1
        assert rig.bootloader.received == [(build.left.name, b"LEFT IMAGE")]
        assert json.loads(rig.state_file.read_text(encoding="utf-8")) == unknown_record(
            build.left, "recording the keymap failed: disk full"
        )
        assert list(rig.state_file.parent.iterdir()) == [rig.state_file]
        assert "Recorded keymap" not in rig.out.getvalue()

    def test_record_that_can_be_neither_written_nor_marked_unknown_is_reported(
        self, tmp_path: Path, build: Build, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rig = make_rig(tmp_path)
        seed_previous_record(rig)
        refuse_replace(monkeypatch, times=2)

        status = rig.flash(build.left)

        assert status == 1
        assert rig.state_file.read_text(encoding="utf-8") == PREVIOUS_RECORD
        assert list(rig.state_file.parent.iterdir()) == [rig.state_file]
        assert "still names the previous keymap" in rig.out.getvalue()
