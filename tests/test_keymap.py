from pathlib import Path

import pytest

from adv360_flash.commands import CommandError, CommandResult
from adv360_flash.keymap import (
    GitKeymapHistory,
    Keymap,
    KeymapLookupError,
    Skipped,
    find_repository_root,
    resolve_keymap,
)

from .fakes import (
    KEYMAP_TEXT,
    NEWER,
    OLDER,
    SHA,
    FakeHistory,
    ScriptedRunner,
    failed,
    firmware_at,
    ok,
)


class TestFindRepositoryRoot:
    cwd = Path("/work/dir")

    @pytest.mark.parametrize(
        ("reply", "root"),
        [
            (ok("/x/repo\n"), Path("/x/repo")),
            (CommandResult(128, "/x/repo\n", "fatal: not a git repository"), cwd),
            (CommandError("cannot run git: gone"), cwd),
            (ok(""), cwd),
            (ok("\n"), cwd),
        ],
        ids=["toplevel", "non-zero-exit", "runner-fails", "no-output", "blank-output"],
    )
    def test_root_is_gits_toplevel_or_else_the_working_directory(
        self, reply: CommandResult | CommandError, root: Path
    ) -> None:
        runner = ScriptedRunner([reply])

        assert find_repository_root(self.cwd, runner) == root

        assert runner.calls == [("git", "-C", str(self.cwd), "rev-parse", "--show-toplevel")]
        assert runner.timeouts == [30.0]


class TestResolveKeymap:
    def test_firmware_without_a_commit_is_skipped(self, tmp_path: Path) -> None:
        history = FakeHistory(KEYMAP_TEXT)
        firmware = firmware_at(tmp_path / f"{NEWER}-xxxxxx-left.uf2")
        firmware.snapshot_path.write_text(KEYMAP_TEXT, encoding="utf-8")

        result = resolve_keymap(firmware, history)

        assert isinstance(result, Skipped)
        assert "carries no commit" in result.reason
        assert history.asked == []

    def test_snapshot_beside_the_firmware_wins_over_git(self, tmp_path: Path) -> None:
        history = FakeHistory("from git")
        firmware = firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2")
        firmware.snapshot_path.write_text("from snapshot", encoding="utf-8")

        result = resolve_keymap(firmware, history)

        assert result == Keymap(SHA, "snapshot", "from snapshot")
        assert history.asked == []

    def test_git_supplies_the_keymap_when_there_is_no_snapshot(self, tmp_path: Path) -> None:
        history = FakeHistory("from git")
        (tmp_path / f"{OLDER}-{SHA}.keymap").write_text("another build", encoding="utf-8")

        result = resolve_keymap(firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2"), history)

        assert result == Keymap(SHA, "git", "from git")
        assert history.asked == [SHA]

    def test_reason_names_both_missing_sources(self, tmp_path: Path) -> None:
        firmware = firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2")

        result = resolve_keymap(firmware, FakeHistory())

        assert isinstance(result, Skipped)
        assert firmware.snapshot_path.name in result.reason
        assert "git fetch origin failed: offline" in result.reason

    def test_unreadable_snapshot_is_skipped_without_falling_back_to_git(
        self, tmp_path: Path
    ) -> None:
        history = FakeHistory("from git")
        firmware = firmware_at(tmp_path / f"{NEWER}-{SHA}-left.uf2")
        firmware.snapshot_path.mkdir()

        result = resolve_keymap(firmware, history)

        assert isinstance(result, Skipped)
        assert "cannot read the keymap snapshot" in result.reason
        assert history.asked == []


class TestGitKeymapHistory:
    repo = Path("/repo")

    def git(self, *args: str) -> tuple[str, ...]:
        return ("git", "-C", str(self.repo), *args)

    def test_present_commit_is_shown_without_fetching(self) -> None:
        runner = ScriptedRunner([ok(), ok(KEYMAP_TEXT)])

        text = GitKeymapHistory(self.repo, runner).keymap_at(SHA)

        assert text == KEYMAP_TEXT
        assert runner.calls == [
            self.git("cat-file", "-e", f"{SHA}^{{commit}}"),
            self.git("show", f"{SHA}:config/adv360.keymap"),
        ]

    def test_missing_commit_is_fetched_then_shown(self) -> None:
        runner = ScriptedRunner([failed(), ok(), ok(), ok(KEYMAP_TEXT)])

        text = GitKeymapHistory(self.repo, runner).keymap_at(SHA)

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
            ([CommandError("git -C timed out")], "timed out"),
            ([failed(), CommandError("cannot run git: gone")], "cannot run git"),
            ([ok(), CommandError("git -C timed out")], "timed out"),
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
        self, replies: list[CommandResult | CommandError], reason: str
    ) -> None:
        runner = ScriptedRunner(replies)

        with pytest.raises(KeymapLookupError, match=reason):
            GitKeymapHistory(self.repo, runner).keymap_at(SHA)

        assert len(runner.calls) == len(replies)
