from importlib.metadata import version

from typer.testing import CliRunner

from nightshift.cli import app

runner = CliRunner()


def test_help() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Night Shift" in result.output


def test_version_matches_distribution() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"nightshift {version('night-shift')}"


def test_unknown_command_fails() -> None:
    result = runner.invoke(app, ["unknown-command"])
    assert result.exit_code != 0
