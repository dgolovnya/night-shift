import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from nightshift.cli import app
from nightshift.recovery import Trace, describe

runner = CliRunner()
GOLDEN = Path(__file__).parent / "golden" / "sample-v1.json"
MARKER = "SYNTHETIC-NEVER-PRINT"
ARGS = ["demo", "--config", "sample-team/team.toml", "--scenario"]


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["init", "--template", "sample"]).exit_code == 0
    root = tmp_path / "sample-team"
    config = root / "team.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            'instructions = "', f'instructions = "{MARKER} '
        ),
        encoding="utf-8",
    )
    (tmp_path / "nightshift.py").write_text("raise RuntimeError('wrong import')")
    (root / "sitecustomize.py").write_text("raise RuntimeError('wrong import')")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", MARKER)
    return root


@pytest.mark.parametrize(
    ("scenario", "effects", "reason"),
    [
        ("restart-after-review", 2, "await the owner"),
        ("revoked", 1, "revoked"),
        ("expired-window", 0, "expired"),
        ("rework", 3, "Candidate B"),
        ("scope-expansion", 2, "scope"),
        ("budget-expansion", 2, "budget"),
    ],
)
def test_recovery_cli(workspace: Path, scenario: str, effects: int, reason: str) -> None:
    output = runner.invoke(app, [*ARGS, scenario, "--format", "json"])
    assert output.exit_code == 0, output.output
    assert MARKER not in output.output
    assert [p.name for p in (workspace / ".nightshift").iterdir()] == [".gitignore"]
    trace = Trace.model_validate_json(output.output)
    assert trace.source == "simulated" and trace.scenario == scenario
    assert trace.run_id == "sample-v1-" + scenario
    assert reason in trace.reason and reason in describe(trace)
    assert len(set(trace.workers)) == len(trace.workers)
    assert trace.effects == effects
    first = trace.interrupted
    assert first.thread_id == "sample-v1-11-1"
    assert (first.candidates, first.reviews) == (1, 1)
    assert [e.agent_id for e in first.events[:3]] == ["coordinator", "developer", "reviewer"]
    assert trace.corrections == int(scenario == "rework")
    if scenario == "expired-window":
        assert trace.report is None and not first.qa and trace.lookups == 0
        assert len(trace.workers) == 2
        return
    assert first.qa == 1 and trace.lookups == 1 and trace.report
    assert first.events == trace.report.items[0].evidence
    if scenario == "revoked":
        assert [i.task_id for i in trace.report.items] == ["11", "12"]
        assert trace.report.items[1].recovery == "interrupted"
        assert trace.report.total.cost_usd == "0.35"
        return
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    golden["run_id"] = trace.run_id
    golden["items"][0]["recovery"] = "recovered"
    golden["items"][0]["reason"] = (
        "Resumed from the committed review. QA passed without repeating review."
    )
    assert trace.report.model_dump(mode="json") == golden
    returned = scenario != "restart-after-review"
    assert trace.duplicate_refused == returned
    assert len(trace.workers) == (3 if returned else 2)
    if scenario == "rework":
        assert trace.next_report and trace.next_report.total.returns == 1
        assert trace.next_report.total.cost_usd == "0.30"
        (b,) = trace.next_report.items
        assert b.candidate_id == "B" and b.status == "awaiting_owner"
        assert b.attempts == ("11-attempt-2",)
        assert [e.evidence for e in b.evidence[-2:]] == [("review-B",), ("all-tied",)]
    else:
        assert trace.next_report is None


def test_recovery_requires_valid_workspace(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny(*args: object, **kwargs: object) -> None:
        pytest.fail("worker launched with invalid workspace")

    monkeypatch.setattr("subprocess.Popen", deny)
    assert runner.invoke(app, [*ARGS, "rework", "--missing-cost"]).exit_code == 1
    (workspace / "policy.toml").write_text(MARKER)
    result = runner.invoke(app, [*ARGS, "rework"])
    assert result.exit_code == 1 and MARKER not in result.output
