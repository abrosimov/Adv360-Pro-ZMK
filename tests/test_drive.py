from pathlib import Path
from typing import IO

import pytest

from adv360_flash.drive import (
    DriveTimeoutError,
    DriveWatcher,
    FlashError,
    copy_firmware,
    list_uf2_volumes,
)

from .fakes import NEWER, SHA, FakeClock, refuse_fsync_once, touch


class ScriptedVolumes:
    def __init__(self, *snapshots: set[str]) -> None:
        self.__snapshots = [
            frozenset(Path("/fake") / drive for drive in mounted) for mounted in snapshots
        ]

    def __call__(self) -> frozenset[Path]:
        if len(self.__snapshots) > 1:
            return self.__snapshots.pop(0)
        return self.__snapshots[0]


def watcher_over(volumes: ScriptedVolumes, clock: FakeClock) -> DriveWatcher:
    return DriveWatcher(volumes, clock.monotonic, clock.sleep, poll_interval=1.0)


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


class TestListUf2Volumes:
    def test_only_volumes_holding_the_info_file_are_drives(self, tmp_path: Path) -> None:
        touch(tmp_path / "ADV360PRO" / "INFO_UF2.TXT")
        touch(tmp_path / "Backup" / "notes.txt")
        (tmp_path / "Odd" / "INFO_UF2.TXT").mkdir(parents=True)
        touch(tmp_path / "loose-file")

        assert list_uf2_volumes(tmp_path) == frozenset({tmp_path / "ADV360PRO"})

    def test_missing_root_has_no_drives(self, tmp_path: Path) -> None:
        assert list_uf2_volumes(tmp_path / "Volumes") == frozenset()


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

        with pytest.raises(DriveTimeoutError, match="within 3 s"):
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
            with pytest.raises(DriveTimeoutError):
                watcher.wait_for_new(frozenset(), 3.0)

    def test_two_drives_at_once_are_refused(self) -> None:
        watcher = watcher_over(ScriptedVolumes({"A", "B"}), FakeClock())

        with pytest.raises(FlashError, match="/fake/A, /fake/B"):
            watcher.wait_for_new(frozenset(), 10.0)

    def test_wait_until_gone_succeeds_once_the_drive_unmounts(self) -> None:
        watcher = watcher_over(ScriptedVolumes({"A"}, {"A"}, {"OTHER"}), FakeClock())

        assert watcher.wait_until_gone(Path("/fake/A"), 5.0) is True

    def test_wait_until_gone_gives_up_at_the_timeout(self) -> None:
        clock = FakeClock()
        watcher = watcher_over(ScriptedVolumes({"A"}), clock)

        assert watcher.wait_until_gone(Path("/fake/A"), 5.0) is False
        assert clock.now == 1005.0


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

        copy_firmware(source, volume, lambda drive: asked.append(drive) is None)

        assert (volume / source.name).read_bytes() == self.image
        assert asked == []

    def test_unreadable_source_is_an_error_and_nothing_is_written(self, tmp_path: Path) -> None:
        volume = tmp_path / "ADV360PRO"
        volume.mkdir()

        with pytest.raises(FlashError, match="cannot read"):
            copy_firmware(tmp_path / "absent.uf2", volume, lambda _: True)

        assert list(volume.iterdir()) == []

    def test_drive_that_cannot_be_opened_is_an_error_even_if_gone(self, tmp_path: Path) -> None:
        source, volume = self.arrange(tmp_path)
        volume.rmdir()

        with pytest.raises(FlashError, match="copying"):
            copy_firmware(source, volume, lambda _: True)

    @pytest.mark.parametrize("gone", [True, False])
    def test_error_before_the_whole_image_is_written_is_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: bool
    ) -> None:
        source, volume = self.arrange(tmp_path)
        make_drive_unreliable(
            monkeypatch, volume / source.name, chunk=4096, capacity=len(self.image) - 1
        )

        with pytest.raises(FlashError, match="device not configured"):
            copy_firmware(source, volume, lambda _: gone)

    def test_short_writes_are_continued_until_the_image_is_complete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, volume = self.arrange(tmp_path)
        make_drive_unreliable(
            monkeypatch, volume / source.name, chunk=1000, capacity=len(self.image)
        )

        copy_firmware(source, volume, lambda _: False)

        assert (volume / source.name).read_bytes() == self.image

    def test_sync_error_after_a_full_write_succeeds_when_the_drive_left(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, volume = self.arrange(tmp_path)
        refuse_fsync_once(monkeypatch)
        asked: list[Path] = []

        copy_firmware(source, volume, lambda drive: asked.append(drive) is None)

        assert asked == [volume]

    def test_sync_error_with_the_drive_still_there_is_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source, volume = self.arrange(tmp_path)
        refuse_fsync_once(monkeypatch)

        with pytest.raises(FlashError, match="input/output error"):
            copy_firmware(source, volume, lambda _: False)
