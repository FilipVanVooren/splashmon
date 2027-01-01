"""CLI surface: --version on the monitor and the history subcommand."""

import pytest

from splashmon import __version__
from splashmon.cli import main


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"splashmon {__version__}"


def test_history_version_flag(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["history", "--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"splashmon {__version__}"