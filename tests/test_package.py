"""Foundation tests for the StreamMark package."""

import pytest

from streammark import __version__
from streammark.__main__ import main


def test_package_exposes_version() -> None:
    assert __version__ == "1.0.3"


def test_main_reports_version(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["--version"])

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == "StreamMark 1.0.3"
