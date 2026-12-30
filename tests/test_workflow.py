import socket
from importlib.metadata import version

import pytest
from pydantic import ValidationError

from nightshift import sample_project, workflow, workspace
from nightshift.contracts import Candidate, GitRevision, RoleResult, Team, sample_config
from nightshift.replay import Recording, replay
from nightshift.workflow import RoleContext, run_issue

TEAM = Team.from_toml(sample_config())
SORT, BLOCKED, SUMMARY = replay(mode=TEAM.mode)
FIRST = GitRevision(
    schema_version=1, repository="example/sample", commit_sha="a" * 40, base_ref="sample-v1"
)
SECOND = FIRST.model_copy(update={"commit_sha": "b" * 40})


def changed(recording: Recording, index: int, **fields: object) -> Recording:
    replies = list(recording.replies)
    replies[index] = replies[index].model_copy(update=fields)
    return recording.model_copy(update={"replies": tuple(replies)})


def versioned(revision: GitRevision) -> Recording:
    rec = SORT
    for i in (1, 2, 3):
        rec = changed(rec, i, git=revision)
    return rec


def test_graph_is_offline_and_role_inputs_are_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*args: object, **kwargs: object) -> None:
        raise AssertionError("outbound call")

    for name in ("socket", "getaddrinfo", "create_connection"):
        monkeypatch.setattr(socket, name, deny)
    for var in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"):
        monkeypatch.setenv(var, "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-only")
    monkeypatch.setattr("langsmith.Client.__init__", deny)
    seen: list[RoleContext] = []
    original = workflow._recorded_reply

    def inspect(context: RoleContext, reply: RoleResult) -> RoleResult:
        seen.append(context)
        return original(context, reply)

    monkeypatch.setattr(workflow, "_recorded_reply", inspect)
    for record in (SORT, SUMMARY):
        seen.clear()
        outcome = run_issue(TEAM, record)
        assert outcome.source == "simulated" and outcome.status == "awaiting_owner"
        assert [e.agent_id for e in outcome.events] == [
            "coordinator",
            "developer",
            "reviewer",
            "qa",
        ]
        assert [c.agent.id for c in seen] == [e.agent_id for e in outcome.events]
        assert len({id(c) for c in seen}) == 4
        assert seen[0].input is None and seen[1].input == record.replies[0]
        assert isinstance(outcome.candidate, Candidate)
        assert seen[2].input is seen[3].input is outcome.candidate
        assert outcome == run_issue(TEAM, record)


@pytest.mark.parametrize(
    ("index", "fields"),
    [
        (1, {"candidate_id": "C", "checks": ("empty-summary",), "patch_ref": "patch-C"}),
        (1, {"patch_ref": "other"}),
        (2, {"agent_id": "developer"}),
        (2, {"candidate_id": "B"}),
        (2, {"task_id": "13"}),
        (2, {"evidence": ()}),
        (2, {"evidence": ("forged",)}),
        (2, {"verdict": "fail"}),
        (3, {"verdict": "fail"}),
        (3, {"evidence": ("wrong-check",)}),
    ],
)
def test_bad_proof_stops_at_source(index: int, fields: dict[str, object]) -> None:
    result = run_issue(TEAM, changed(SORT, index, **fields))
    assert result.status == "blocked" and len(result.events) == index + 1
    assert result.events[-1].result == "blocked"


def test_replies_cannot_overrule_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_issue(TEAM, SORT, security_blocker=True)
    assert result.status == "blocked" and result.events[-1].agent_id == "reviewer"
    monkeypatch.setattr(sample_project, "priority_order", sample_project.original_order)
    assert run_issue(TEAM, SORT).reason == "Regression check failed."
    incomplete = SORT.model_copy(update={"replies": SORT.replies[:-1]})
    assert run_issue(TEAM, incomplete).status == "blocked"


def test_disabled_and_unauthorized() -> None:
    disabled = TEAM.model_copy(update={"agents": TEAM.agents[:1]})
    assert run_issue(disabled, SORT).events[-1].result == "blocked"
    with pytest.raises(ValueError):
        run_issue(TEAM, SORT.model_copy(update={"approval": SUMMARY.approval}))
    with pytest.raises(ValueError):
        run_issue(TEAM, BLOCKED)


def test_same_candidate_id_needs_fresh_git_evidence() -> None:
    for revision in (FIRST, SECOND):
        outcome = run_issue(TEAM, versioned(revision), revision=revision)
        assert outcome.status == "awaiting_owner"
        for event in outcome.events[1:]:
            assert event.git == revision and event.candidate_id == "A"
    assert run_issue(TEAM, SORT, revision=SECOND).status == "blocked"
    assert run_issue(TEAM, versioned(SECOND)).status == "blocked"
    for incorrect in (FIRST, None, SECOND.model_copy(update={"repository": "other/sample"})):
        for i in (1, 2, 3):
            mixed = changed(versioned(SECOND), i, git=incorrect)
            result = run_issue(TEAM, mixed, revision=SECOND)
            assert result.status == "blocked" and len(result.events) == i + 1
    with pytest.raises(ValidationError):
        GitRevision.model_validate({**FIRST.model_dump(), "commit_sha": "a" * 7})
    bad = SECOND.model_copy(update={"base_ref": "other"})
    assert run_issue(TEAM, versioned(bad), revision=bad).status == "blocked"


def test_doctor_checks_langgraph(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace, "version", lambda k: "0" if k == "langgraph" else version(k))
    with pytest.raises(workspace.SetupError, match="Runtime mismatch"):
        workspace.check_versions()
