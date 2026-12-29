from pathlib import Path

import pytest

from adv360_flash.commands import CommandError
from adv360_flash.render import (
    KeymapRenderer,
    RenderError,
    layer_file_name,
    parse_layer_names,
    unquote_yaml_scalar,
)

from .fakes import DRAWER_YAML, EXPECTED_LAYERS, KEYMAP_TEXT, FakeKeymapDrawer


class TestParseLayerNames:
    def test_block_layers_are_listed_in_order_and_other_sections_ignored(self) -> None:
        assert parse_layer_names(DRAWER_YAML) == ("Base", "Num Pad / F", "on")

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

        assert parse_layer_names(yaml_text) == ("Base", "Fn")

    def test_inline_layer_with_a_quoted_name_is_listed_under_that_name(self) -> None:
        yaml_text = "layers:\n  'a: b': [A, B]\n  Fn: [C]\n"

        assert parse_layer_names(yaml_text) == ("a: b", "Fn")

    def test_colons_inside_inline_keys_do_not_become_part_of_the_name(self) -> None:
        yaml_text = "layers:\n  Base: [A, 'x: y', ': ', 'z:']\n  Fn: ['b: c', D]\n"

        assert parse_layer_names(yaml_text) == ("Base", "Fn")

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

        assert parse_layer_names(yaml_text) == ("Base", "Fn")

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
        assert parse_layer_names(f"layers:\n  {key}:\n  - A\n") == (name,)

    @pytest.mark.parametrize(
        "yaml_text",
        ["", "layers: {}\n", "layout: {zmk_keyboard: adv360}\n", "other:\n  Base:\n"],
    )
    def test_document_without_layers_has_no_names(self, yaml_text: str) -> None:
        assert parse_layer_names(yaml_text) == ()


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
        assert unquote_yaml_scalar(text) == value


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
        assert layer_file_name(index, name) == file


class TestKeymapRenderer:
    def test_every_layer_is_drawn_with_the_pinned_tool_and_physical_layout(
        self, tmp_path: Path
    ) -> None:
        drawer = FakeKeymapDrawer()
        layout = tmp_path / "layout.dtsi"

        layers = KeymapRenderer(drawer, layout).render(KEYMAP_TEXT, tmp_path)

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
            (FakeKeymapDrawer(raises=CommandError("cannot run uvx")), "cannot run uvx"),
        ],
        ids=["parse-fails", "draw-fails", "no-svg", "no-layers", "runner-fails"],
    )
    def test_failures_are_render_errors(
        self, tmp_path: Path, drawer: FakeKeymapDrawer, reason: str
    ) -> None:
        renderer = KeymapRenderer(drawer, tmp_path / "layout.dtsi")

        with pytest.raises(RenderError, match=reason):
            renderer.render(KEYMAP_TEXT, tmp_path)

    def test_parse_output_that_is_not_utf8_is_a_render_error_before_any_draw(
        self, tmp_path: Path
    ) -> None:
        drawer = FakeKeymapDrawer(b"layers:\n  Base: [\xff]\n")
        renderer = KeymapRenderer(drawer, tmp_path / "layout.dtsi")

        with pytest.raises(RenderError, match="not UTF-8"):
            renderer.render(KEYMAP_TEXT, tmp_path)

        assert [call[6] for call in drawer.calls] == ["parse"]
        assert list(tmp_path.iterdir()) == []
