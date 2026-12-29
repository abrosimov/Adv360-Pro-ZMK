from pathlib import Path

import pytest

from .fakes import KEYMAP_TEXT, NEWER, SHA, Build, touch


@pytest.fixture
def build(tmp_path: Path) -> Build:
    """Both halves of one build, with its keymap snapshot, in tmp_path / "firmware"."""
    directory = tmp_path / "firmware"
    left = touch(directory / f"{NEWER}-{SHA}-left.uf2", b"LEFT IMAGE")
    right = touch(directory / f"{NEWER}-{SHA}-right.uf2", b"RIGHT IMAGE")
    (directory / f"{NEWER}-{SHA}.keymap").write_text(KEYMAP_TEXT, encoding="utf-8")
    return Build(left, right)
