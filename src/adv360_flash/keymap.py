from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol

from adv360_flash.commands import CommandError, CommandResult, CommandRunner, last_line
from adv360_flash.firmware import NO_COMMIT, Firmware

type KeymapOrigin = Literal["snapshot", "git"]

KEYMAP_PATH_IN_REPO: Final = "config/adv360.keymap"
GIT_LOCAL_TIMEOUT_S: Final = 30.0
GIT_FETCH_TIMEOUT_S: Final = 120.0


class KeymapLookupError(Exception):
    pass


@dataclass(frozen=True)
class Keymap:
    sha: str
    origin: KeymapOrigin
    text: str


@dataclass(frozen=True)
class Skipped:
    reason: str


class KeymapHistory(Protocol):
    def keymap_at(self, sha: str) -> str: ...


def find_repository_root(cwd: Path, run: CommandRunner) -> Path:
    try:
        shown = run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], timeout=GIT_LOCAL_TIMEOUT_S
        )
    except CommandError:
        return cwd
    top = shown.stdout.strip()
    return Path(top) if shown.returncode == 0 and top else cwd


class GitKeymapHistory:
    def __init__(self, repo: Path, run: CommandRunner) -> None:
        self.__repo = repo
        self.__run = run

    def keymap_at(self, sha: str) -> str:
        if not self.__has_commit(sha):
            self.__fetch()
            if not self.__has_commit(sha):
                raise KeymapLookupError(
                    f"commit {sha} is neither in the local repository nor on origin"
                )
        shown = self.__git(["show", f"{sha}:{KEYMAP_PATH_IN_REPO}"], GIT_LOCAL_TIMEOUT_S)
        if shown.returncode != 0:
            raise KeymapLookupError(f"{KEYMAP_PATH_IN_REPO} does not exist at commit {sha}")
        return shown.stdout

    def __has_commit(self, sha: str) -> bool:
        return (
            self.__git(["cat-file", "-e", f"{sha}^{{commit}}"], GIT_LOCAL_TIMEOUT_S).returncode == 0
        )

    def __fetch(self) -> None:
        fetched = self.__git(["fetch", "--quiet", "origin"], GIT_FETCH_TIMEOUT_S)
        if fetched.returncode != 0:
            raise KeymapLookupError(f"git fetch origin failed: {last_line(fetched.stderr)}")

    def __git(self, args: Sequence[str], timeout: float) -> CommandResult:
        try:
            return self.__run(["git", "-C", str(self.__repo), *args], timeout=timeout)
        except CommandError as err:
            raise KeymapLookupError(str(err)) from err


def resolve_keymap(firmware: Firmware, history: KeymapHistory) -> Keymap | Skipped:
    sha = firmware.sha
    if sha is None:
        return Skipped(f"{firmware.path.name} carries no commit ({NO_COMMIT}: built outside git)")
    snapshot = firmware.snapshot_path
    try:
        return Keymap(sha, "snapshot", snapshot.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    except OSError as err:
        return Skipped(f"cannot read the keymap snapshot {snapshot}: {err}")
    except UnicodeDecodeError as err:
        return Skipped(f"the keymap snapshot {snapshot} is not UTF-8 text ({err})")
    try:
        return Keymap(sha, "git", history.keymap_at(sha))
    except KeymapLookupError as err:
        return Skipped(
            f"there is no keymap snapshot {snapshot.name} next to the firmware, and {err}"
        )
