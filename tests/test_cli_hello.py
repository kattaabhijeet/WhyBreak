"""Tests for the Phase 0 CLI entry point and hello command."""

from __future__ import annotations

import subprocess
import sys

from whybreak import __version__
from whybreak.cli import main


def test_hello_default(capsys) -> None:
    exit_code = main(["hello"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert f"whybreak v{__version__}: hello, developer!" in captured.out


def test_hello_custom_name(capsys) -> None:
    exit_code = main(["hello", "--name", "alice"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "hello, alice!" in captured.out


def test_help_flag_prints_help(capsys) -> None:
    try:
        main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    captured = capsys.readouterr()
    assert "usage: whybreak" in captured.out


def test_module_entrypoint_runs() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "whybreak.cli", "hello"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert f"whybreak v{__version__}: hello, developer!" in proc.stdout

