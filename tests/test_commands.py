import sys
from pathlib import Path

import pytest

from adv360_flash.commands import CommandError, CommandResult, run_command


class TestRunCommand:
    def test_output_and_exit_code_are_returned_not_raised(self) -> None:
        script = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"

        result = run_command([sys.executable, "-c", script], timeout=30.0)

        assert result == CommandResult(3, "out\n", "err\n")

    def test_undecodable_output_is_replaced(self) -> None:
        script = "import sys; sys.stdout.buffer.write(b'a\\xffb')"

        result = run_command([sys.executable, "-c", script], timeout=30.0)

        assert result.stdout == "a\ufffdb"

    def test_timeout_is_a_command_error(self) -> None:
        with pytest.raises(CommandError, match="timed out"):
            run_command([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.2)

    def test_missing_program_is_a_command_error(self, tmp_path: Path) -> None:
        with pytest.raises(CommandError, match="cannot run"):
            run_command([str(tmp_path / "no-such-program")], timeout=5.0)
