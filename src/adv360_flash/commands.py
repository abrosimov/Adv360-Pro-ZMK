import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol


class CommandError(Exception):
    pass


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def __call__(self, args: Sequence[str], *, timeout: float) -> CommandResult: ...


def run_command(args: Sequence[str], *, timeout: float) -> CommandResult:
    try:
        completed = subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as err:
        raise CommandError(f"{' '.join(args[:2])} timed out after {timeout:.0f} s") from err
    except OSError as err:
        raise CommandError(f"cannot run {args[0]}: {err}") from err
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def last_line(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else "no output"
