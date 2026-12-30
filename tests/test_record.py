import json
import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from adv360_flash.keymap import Keymap
from adv360_flash.record import (
    StateDocument,
    build_state,
    promote_renders,
    renders_root,
    stage_renders_dir,
    state_file_path,
    write_state,
)

from .fakes import (
    EXPECTED_LAYERS,
    FLASHED_AT,
    FLASHED_AT_UTC,
    KEYMAP_TEXT,
    NEWER,
    SHA,
    firmware_at,
    touch,
)


def state_document(tmp_path: Path) -> StateDocument:
    return build_state(
        firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2"),
        Keymap(SHA, "git", KEYMAP_TEXT),
        tmp_path / SHA,
        EXPECTED_LAYERS[:2],
        FLASHED_AT,
    )


class TestXdgPaths:
    home = Path("/home/u")

    @pytest.mark.parametrize(
        ("locate", "variable", "fallback", "tail"),
        [
            (state_file_path, "XDG_STATE_HOME", ".local/state", "keyboard/adv360.json"),
            (renders_root, "XDG_DATA_HOME", ".local/share", "keyboard/adv360"),
        ],
        ids=["state-file", "renders-root"],
    )
    @pytest.mark.parametrize(
        ("value", "base"),
        [
            (None, None),
            ("", None),
            ("relative/dir", None),
            ("~/xdg", None),
            ("/custom/dir", "/custom/dir"),
        ],
    )
    def test_only_an_absolute_xdg_variable_moves_the_location(
        self,
        locate: Callable[[Mapping[str, str], Path], Path],
        variable: str,
        fallback: str,
        tail: str,
        value: str | None,
        base: str | None,
    ) -> None:
        env = {} if value is None else {variable: value}
        expected = Path(base) if base else self.home / fallback

        assert locate(env, self.home) == expected / tail


class TestState:
    def test_document_records_the_flash_in_utc(self, tmp_path: Path) -> None:
        assert state_document(tmp_path) == {
            "sha": SHA,
            "firmware": f"{NEWER}-{SHA}-left.uf2",
            "flashed_at": FLASHED_AT_UTC,
            "keymap_source": "git",
            "renders_dir": str(tmp_path / SHA),
            "layers": [
                {"index": 0, "name": "Base", "file": "00-Base.svg"},
                {"index": 1, "name": "Num Pad / F", "file": "01-Num_Pad_F.svg"},
            ],
        }

    @pytest.mark.parametrize("previous", [None, "x" * 10_000], ids=["new", "replaced"])
    def test_written_document_reads_back_and_leaves_no_temporary(
        self, tmp_path: Path, previous: str | None
    ) -> None:
        path = tmp_path / "deep" / "keyboard" / "adv360.json"
        if previous is not None:
            path.parent.mkdir(parents=True)
            path.write_text(previous, encoding="utf-8")
        document = state_document(tmp_path)

        write_state(path, document)

        assert json.loads(path.read_text(encoding="utf-8")) == document
        assert list(path.parent.iterdir()) == [path]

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
            write_state(path, state_document(tmp_path))

        assert path.read_text(encoding="utf-8") == "previous"
        assert list(path.parent.iterdir()) == [path]


class TestRenderDirectories:
    def test_each_staging_directory_is_new_and_inside_the_root(self, tmp_path: Path) -> None:
        root = tmp_path / "data" / "adv360"

        first = stage_renders_dir(root, SHA)
        second = stage_renders_dir(root, SHA)

        assert first != second
        assert {first.parent, second.parent} == {root}
        assert stat.S_ISDIR(first.stat().st_mode)
        assert not (root / SHA).exists()

    @pytest.mark.parametrize("previous", [False, True], ids=["first-flash", "same-sha-again"])
    def test_promotion_replaces_the_commit_directory(self, tmp_path: Path, previous: bool) -> None:
        if previous:
            touch(tmp_path / SHA / "stale.svg")
            touch(tmp_path / SHA / "sub" / "stale.svg")
        staging = stage_renders_dir(tmp_path, SHA)
        touch(staging / "00-Base.svg", b"new")

        destination = promote_renders(staging, tmp_path, SHA)

        assert destination == tmp_path / SHA
        assert list(tmp_path.iterdir()) == [destination]
        assert list(destination.iterdir()) == [destination / "00-Base.svg"]
