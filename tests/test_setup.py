import socket
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from nightshift import workspace
from nightshift.cli import app

runner = CliRunner()
INIT = ["init", "--template", "sample", "--output", "./scripted"]
CONFIG = ["--config", "./scripted/team.toml"]


@pytest.fixture(autouse=True)
def isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    def deny(*args: object, **kwargs: object) -> None:
        raise AssertionError("offline commands cannot use a socket or DNS")

    for api in ("socket", "getaddrinfo", "create_connection"):
        monkeypatch.setattr(socket, api, deny)
    monkeypatch.setenv("MODEL_API_KEY", "DO-NOT-PRINT")


def snapshot(folder: Path) -> dict[Path, bytes]:
    return {f.relative_to(folder): f.read_bytes() for f in folder.rglob("*") if f.is_file()}


@pytest.mark.parametrize("writer", [False, True])
def test_offline_roundtrip(writer: bool) -> None:
    scripted = INIT + (["--writer"] if writer else [])
    preview = runner.invoke(app, [*scripted, "--dry-run"])
    assert preview.exit_code == 0
    assert "scratch.patch" in preview.output and "agents/qa/RULES.md" in preview.output
    assert ("draft.write" in preview.output) == writer
    assert not list(Path.cwd().iterdir())
    assert runner.invoke(app, scripted).exit_code == 0
    answers = "interactive\n" + ("y" if writer else "n") + "\ny\n"
    wizard = runner.invoke(app, ["init"], input=answers)
    assert wizard.exit_code == 0, wizard.output
    before = snapshot(Path("scripted"))
    assert before == snapshot(Path("interactive"))
    assert runner.invoke(app, ["validate", *CONFIG]).exit_code == 0
    result = runner.invoke(app, ["doctor", "--offline", *CONFIG])
    assert result.exit_code == 0, result.output
    assert "DO-NOT-PRINT" not in result.output
    assert "OK storage" in result.output
    assert runner.invoke(app, INIT).exit_code != 0
    assert snapshot(Path("scripted")) == before


def test_generated_tests_are_runnable() -> None:
    assert runner.invoke(app, INIT).exit_code == 0
    subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd="scripted",
        check=True,
        timeout=30,
    )


def test_refuse_existing_and_cancel() -> None:
    Path("scripted").write_bytes(b"keep")
    assert runner.invoke(app, INIT).exit_code != 0
    assert Path("scripted").read_bytes() == b"keep"
    result = runner.invoke(app, ["init"], input="cancelled\nn\nn\n")
    assert "Cancelled" in result.output
    assert not Path("cancelled").exists()


@pytest.mark.parametrize(
    "name",
    [
        "../escape",
        "./../escape",
        "/abs",
        r"..\escape",
        r"C:\abs",
        "C:drive",
        "folder/child",
        r"\\host\share",
        "nul.txt",
        "aux",
        "name:stream",
        ".",
        "..",
        ".git",
        "foo.",
        "",
    ],
)
def test_refuse_unsafe_output(name: str) -> None:
    result = runner.invoke(app, [*INIT[:-1], name])
    assert result.exit_code != 0
    assert not list(Path.cwd().iterdir())


def test_refuse_symlinks() -> None:
    Path("other").mkdir()
    link = Path("scripted")
    if sys.platform == "win32":
        # A junction needs no developer mode or elevated symlink privilege.
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", "scripted", "other"], check=True)
        assert link.is_junction()
    else:
        link.symlink_to("other", target_is_directory=True)
    assert runner.invoke(app, INIT).exit_code != 0
    assert runner.invoke(app, ["doctor", "--offline", *CONFIG]).exit_code != 0
    assert not list(Path("other").iterdir())


def test_linked_storage_is_never_probed() -> None:
    assert runner.invoke(app, INIT).exit_code == 0
    state = Path("scripted/.nightshift")
    state.rename("other")
    if sys.platform == "win32":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", r"scripted\.nightshift", "other"], check=True
        )
    else:
        state.symlink_to("../other", target_is_directory=True)
    result = runner.invoke(app, ["doctor", "--offline", *CONFIG])
    assert result.exit_code != 0 and "links or junctions" in result.output


def test_staging_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("DO-NOT-PRINT")

    monkeypatch.setattr(Path, "write_text", fail)
    result = runner.invoke(app, INIT)
    assert result.exit_code != 0 and "DO-NOT-PRINT" not in result.output
    assert not list(Path.cwd().iterdir())


@pytest.mark.parametrize(
    "bad",
    [
        'token = "DO-NOT-PRINT"',
        "DO-NOT-PRINT =",
        'schema_version = "DO-NOT-PRINT"',
        'mode = "DO-NOT-PRINT"',
        'DO-NOT-PRINT = "key"',
    ],
)
def test_invalid_config_redacted(bad: str) -> None:
    assert runner.invoke(app, INIT).exit_code == 0
    Path("scripted/team.toml").write_text(bad, encoding="utf-8")
    for command in (["validate"], ["doctor", "--offline"]):
        result = runner.invoke(app, [*command, *CONFIG])
        assert result.exit_code != 0
        assert "Invalid team" in result.output and "DO-NOT-PRINT" not in result.output


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("policy.toml", "Policy"),
        ("agents/qa/RULES.md", "Workspace"),
        (".nightshift", "Storage"),
        ("team.toml", "Config missing"),
    ],
)
def test_diagnostics_detect_missing_files(path: str, message: str) -> None:
    assert runner.invoke(app, INIT).exit_code == 0
    Path("scripted", path).rename("held")
    result = runner.invoke(app, ["doctor", "--offline", *CONFIG])
    assert result.exit_code != 0 and message in result.output


def test_policy_is_enforced() -> None:
    assert runner.invoke(app, INIT).exit_code == 0
    policy = Path("scripted/policy.toml")
    policy.write_text(policy.read_text().replace("false", "true"))
    assert runner.invoke(app, ["validate", *CONFIG]).exit_code != 0
    assert runner.invoke(app, ["doctor", *CONFIG]).exit_code != 0
    assert runner.invoke(app, ["doctor", "--offline", *CONFIG]).exit_code != 0


def test_version_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace, "version", lambda _: "0")
    result = runner.invoke(app, ["doctor", "--offline", *CONFIG])
    assert result.exit_code != 0 and "Runtime mismatch" in result.output
