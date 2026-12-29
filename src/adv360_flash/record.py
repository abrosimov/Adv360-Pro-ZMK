import json
import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

from adv360_flash.firmware import Firmware
from adv360_flash.keymap import Keymap, KeymapOrigin
from adv360_flash.render import Layer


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
