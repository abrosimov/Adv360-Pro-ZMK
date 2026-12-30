import json
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from adv360_flash.commands import CommandError, CommandRunner, last_line

KEYMAP_DRAWER: Final = "keymap-drawer==0.23.0"
KEYMAP_DRAWER_PYTHON: Final = "3.14"
# The first parse also installs keymap-drawer and its Python, so it gets far more time than a draw.
KEYMAP_PARSE_TIMEOUT_S: Final = 600.0
KEYMAP_DRAW_TIMEOUT_S: Final = 120.0
# A layer of plain keys is written inline as a flow sequence that may wrap onto further lines.
LAYER_KEY: Final = re.compile(
    r"  (?P<name>'(?:[^']|'')*'|\"(?:[^\"\\]|\\.)*\"|(?:[^\s'\"-]|-\S)(?:[^:]|:\S)*):(?: \[.*)?"
)
UNSAFE_FILE_CHARS: Final = re.compile(r"[^A-Za-z0-9_-]+")


class RenderError(Exception):
    pass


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
                draw = ["draw", "-d", str(self.__layout), "-s", layer.name, "-o", str(output)]
                self.__keymap([*draw, str(parsed)], KEYMAP_DRAW_TIMEOUT_S)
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
