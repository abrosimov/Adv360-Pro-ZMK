import json
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from adv360_flash import cli
from adv360_flash.cli import Options, main, parse_half_choice, parse_options
from adv360_flash.commands import CommandResult, run_command
from adv360_flash.flasher import Flasher

from .fakes import (
    KEYMAP_TEXT,
    NEWER,
    SHA,
    FakeBootloader,
    FakeKeymapDrawer,
    ScriptedRunner,
    ok,
    touch,
)


class TestParseOptions:
    repo = Path("/x/repo")

    def test_defaults_to_the_repository_firmware_directory_and_both_halves(self) -> None:
        options = parse_options([], self.repo)

        assert options == Options(self.repo / "firmware", None, 120.0)

    def test_explicit_arguments_are_read_and_home_is_expanded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))

        options = parse_options(["~/fw.zip", "--half", "right", "--timeout", "2.5"], self.repo)

        assert options == Options(tmp_path / "fw.zip", "right", 2.5)

    @pytest.mark.parametrize(
        "argv",
        [["--timeout", "0"], ["--timeout", "-1"], ["--timeout", "soon"], ["--half", "middle"]],
    )
    def test_bad_arguments_exit_with_usage_error(self, argv: list[str]) -> None:
        with pytest.raises(SystemExit) as caught:
            parse_options(argv, self.repo)

        assert caught.value.code == 2

    @pytest.mark.parametrize("value", [None, "left", "right", "both"])
    def test_half_choice_is_passed_through(self, value: str | None) -> None:
        assert parse_half_choice(value) == value

    def test_unknown_half_choice_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="unknown half"):
            parse_half_choice("Left")


class TestMain:
    def test_selection_error_exits_2_and_is_printed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        status = main([str(tmp_path)])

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

        monkeypatch.setattr(Flasher, "flash", interrupted)

        status = main([str(source)])

        assert status == 130
        assert "aborted" in capsys.readouterr().err

    def test_default_source_is_the_firmware_directory_of_the_working_directorys_repository(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        repo = tmp_path / "repo"
        runner = ScriptedRunner([ok(f"{repo}\n")])
        monkeypatch.setattr(cli, "run_command", runner)

        status = main([])

        assert status == 2
        assert capsys.readouterr().err == f"error: {repo / 'firmware'} does not exist\n"
        assert runner.calls == [("git", "-C", str(Path.cwd()), "rev-parse", "--show-toplevel")]

    def test_flash_takes_the_keymap_and_layout_from_the_repository_and_records_under_xdg(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        source = touch(tmp_path / f"{NEWER}-{SHA}-left.uf2", b"LEFT IMAGE")
        drawer = FakeKeymapDrawer()
        bootloader = FakeBootloader(tmp_path / "volumes")
        git_calls: list[tuple[str, ...]] = []

        def run(args: Sequence[str], *, timeout: float) -> CommandResult:
            if args[0] != "git":
                return drawer(args, timeout=timeout)
            git_calls.append(tuple(args))
            if "rev-parse" in args:
                return ok(f"{repo}\n")
            return ok(KEYMAP_TEXT) if "show" in args else ok()

        monkeypatch.setattr(cli, "run_command", run)
        monkeypatch.setattr(cli, "DriveWatcher", bootloader.watcher)
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

        status = main([str(source)])

        assert status == 0
        assert bootloader.received == [(source.name, b"LEFT IMAGE")]
        assert [call[:4] for call in git_calls[1:]] == [
            ("git", "-C", str(repo), "cat-file"),
            ("git", "-C", str(repo), "show"),
        ]
        layout = repo / "config/boards/arm/adv360/adv360-layouts.dtsi"
        assert {call[call.index("-d") + 1] for call in drawer.calls[1:]} == {str(layout)}
        record = json.loads((tmp_path / "state/keyboard/adv360.json").read_text(encoding="utf-8"))
        assert (record["sha"], record["keymap_source"], record["renders_dir"]) == (
            SHA,
            "git",
            str(tmp_path / "data/keyboard/adv360" / SHA),
        )


class TestConsoleScript:
    script = Path(sys.executable).with_name("adv360-flash")

    def test_outside_a_repository_the_firmware_directory_is_sought_in_the_working_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
        monkeypatch.chdir(tmp_path)

        result = run_command([str(self.script)], timeout=60.0)

        assert result == CommandResult(2, "", f"error: {Path.cwd() / 'firmware'} does not exist\n")

    def test_usage_error_names_the_installed_command(self) -> None:
        result = run_command([str(self.script), "--half", "middle"], timeout=60.0)

        assert result.returncode == 2
        assert result.stderr.startswith("usage: adv360-flash ")
