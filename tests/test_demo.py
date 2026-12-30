import json
import socket
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from nightshift.cli import app
from nightshift.contracts import Team, sample_config
from nightshift.replay import START, STOP, replay
from nightshift.reporting import Return, SharedCost, markdown, summarize
from nightshift.scheduler import Batch, Job, Scheduler

GOLDEN = Path(__file__).parent / "golden"
TEAM = Team.from_toml(sample_config())
ARTIFACT = Path("sample-team/.nightshift/sample-v1.json")
CONFIG = ["--config", "sample-team/team.toml"]
MARKER = "synthetic-secret-never-print"
runner = CliRunner()


@pytest.fixture
def sample(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["init", "--template", "sample"]).exit_code == 0
    config = Path(CONFIG[1])
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            'instructions = "', f'instructions = "{MARKER} '
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MODEL_API_KEY", MARKER)

    def deny(*args: object, **kwargs: object) -> None:
        raise AssertionError("network call")

    for api in ("socket", "getaddrinfo", "create_connection"):
        monkeypatch.setattr(socket, api, deny)


@pytest.fixture
def batch() -> Batch:
    return Scheduler(TEAM).run(
        tuple(Job(schema_version=1, recording=r) for r in replay(mode=TEAM.mode))
    )


@pytest.mark.usefixtures("sample")
def test_demo_goldens_and_duplicate_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    assert runner.invoke(app, ["report", *CONFIG]).exit_code == 1
    assert not ARTIFACT.exists()
    first = runner.invoke(app, ["demo", *CONFIG])
    assert first.exit_code == 0, first.output
    assert first.output == (GOLDEN / "sample-v1.md").read_text(encoding="utf-8")
    data = ARTIFACT.read_bytes()
    assert MARKER.encode() not in data
    assert Batch.model_validate_json(data).source == "simulated"

    def forbidden(*args: object) -> None:
        raise AssertionError("duplicate work")

    monkeypatch.setattr(Scheduler, "run", forbidden)
    for command in ("demo", "report"):
        assert runner.invoke(app, [command, *CONFIG]).output == first.output
        result = runner.invoke(app, [command, *CONFIG, "--format", "json"])
        assert result.exit_code == 0 and MARKER not in result.output
        assert result.output == (GOLDEN / "sample-v1.json").read_text(encoding="utf-8")
        assert ARTIFACT.read_bytes() == data


@pytest.mark.usefixtures("sample")
def test_unknown_cost_visible_in_both_formats() -> None:
    output = runner.invoke(app, ["demo", *CONFIG, "--missing-cost"])
    assert "Incomplete total. Known subtotal USD 0.50." in output.output
    assert not ARTIFACT.exists()
    details = json.loads(
        runner.invoke(app, ["report", *CONFIG, "--format", "json", "--missing-cost"]).output
    )
    assert details["total"]["cost_usd"] is None
    assert details["total"]["known_subtotal_usd"] == "0.50"
    assert details["items"][1]["metrics"]["cost_usd"] is None


@pytest.mark.usefixtures("sample")
@pytest.mark.parametrize("kind", ["corrupt", "modified", "link", "traversal", "linked-storage"])
def test_storage_denied(kind: str) -> None:
    args = CONFIG
    if kind == "modified":
        assert runner.invoke(app, ["demo", *CONFIG]).exit_code == 0
        data = ARTIFACT.read_bytes().replace(b"review-A", MARKER.encode())
        ARTIFACT.write_bytes(data)
    elif kind == "link":
        Path("other").write_text(MARKER)
        ARTIFACT.hardlink_to("other")
    elif kind == "linked-storage":
        Path("other").mkdir()
        ARTIFACT.parent.rename("held")
        if sys.platform == "win32":
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(ARTIFACT.parent), "other"],
                check=True,
            )
        else:
            ARTIFACT.parent.symlink_to("../other", target_is_directory=True)
    elif kind == "traversal":
        args = ["--config", "sample-team/../sample-team/team.toml"]
    else:
        ARTIFACT.write_text(MARKER)
    before = ARTIFACT.read_bytes() if ARTIFACT.exists() else None
    for command in ("demo", "report"):
        output = runner.invoke(app, [command, *args])
        assert output.exit_code == 1 and MARKER not in output.output
        assert (ARTIFACT.read_bytes() if ARTIFACT.exists() else None) == before


def test_morning_report_totals(batch: Batch) -> None:
    report = summarize(batch, "sample-v1")
    assert [i.status for i in report.items] == ["awaiting_owner", "blocked", "awaiting_owner"]
    assert [i.metrics.cost_usd for i in report.items] == ["0.30", "0.05", "0.20"]
    assert report.total.cost_usd == "0.55"
    assert report.total.active_minutes == {
        "coordinator": 4,
        "developer": 16,
        "reviewer": 7,
        "qa": 6,
    }
    assert report.total.duration_minutes == 33 and report.total.tokens is None
    assert report.total.returns == report.total.technical_retries == 0


def test_rework_counted_once(batch: Batch) -> None:
    request = Return(
        schema_version=1,
        request_id="return-A",
        task_id="11",
        candidate_id="A",
        actor="owner",
        at=STOP,
    )
    assert summarize(batch, "sample-v1", returns=(request,)).total.returns == 0
    later = summarize(
        batch, "later", start=STOP, end=STOP + timedelta(days=1), returns=(request, request)
    )
    assert later.total.returns == later.items[0].metrics.returns == 1
    assert later.total.duration_minutes == 0
    requests = tuple(
        request.model_copy(update={"actor": a, "request_id": a, "at": START})
        for a in ("reviewer", "qa", "owner")
    )
    report = summarize(batch, "sample-v1", returns=requests + requests)
    assert report.total.returns == report.items[0].metrics.returns == 3


def test_technical_retry_and_shared_cost_once(batch: Batch) -> None:
    first = batch.results[0]
    attempt = first.attempts[0]
    retry = attempt.model_copy(update={"event_id": "11-retry", "technical_retry": True})
    item = first.model_copy(update={"attempts": (attempt, retry, attempt, retry)})
    combined = batch.model_copy(update={"results": (item, item, *batch.results[1:])})
    fee = SharedCost(schema_version=1, event_id="shared", at=START, usd_cents=5)
    result = summarize(combined, "test", shared=(fee, fee))
    assert result.total.cost_usd == "0.90" and result.items[0].metrics.cost_usd == "0.60"
    assert result.total.technical_retries == 1 and result.total.returns == 0
    assert result.total.duration_minutes == 53 and len(result.shared) == 1
    assert "| Shared |" in markdown(result)
    with pytest.raises(ValueError, match="Conflicting"):
        summarize(batch, "test", shared=(fee, fee.model_copy(update={"usd_cents": 0})))
