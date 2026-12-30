import tomllib
from typing import Any

import pytest
from pydantic import ValidationError

from nightshift.contracts import Approval, Handoff, Team, sample_config

TASK = dict(schema_version=1, task_id="11", base_ref="sample-v1", criteria=["stable ties"])
CANDIDATE = dict(
    schema_version=1,
    task_id="11",
    kind="Candidate",
    agent_id="developer",
    candidate_id="A",
    base_ref="sample-v1",
    patch_ref="patch-A",
    checks=["ties"],
)


def test_core_profiles() -> None:
    team = Team.from_toml(sample_config())
    assert [a.id for a in team.agents] == ["coordinator", "developer", "reviewer", "qa"]
    for agent in team.agents:
        assert agent.output_schema()["title"] == agent.output


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("schema_version", 2),
        ("schema_version", True),
        ("id", "../outside"),
        ("on", "os.system"),
        ("on", "review.passed"),
        ("skills", [dict(schema_version=1, id="acceptance-check")]),
        ("skills", [dict(schema_version=1, id="execute")]),
        ("skills", [dict(schema_version=1, id="acceptance-check")] * 2),
        ("skills", [dict(schema_version=1, id="acceptance-check", command="echo")]),
        ("capabilities", ["owner.approve"]),
        ("capabilities", ["issue.close"]),
        ("command", "echo untrusted"),
        ("output", "Candidate"),
        ("enabled", False),
        ("enabled", "true"),
    ],
)
def test_role_denials(field: str, bad: object) -> None:
    raw = tomllib.loads(sample_config())
    raw["agents"][0][field] = bad
    with pytest.raises(ValidationError):
        Team.model_validate(raw)


def test_team_denials() -> None:
    raw = tomllib.loads(sample_config())
    for changes in [
        dict(agents=raw["agents"][:-1]),
        dict(agents=raw["agents"] + raw["agents"][:1]),
        dict(mode="live"),
        dict(human_acceptance="developer"),
        dict(schema_version=2),
        dict(command="run"),
    ]:
        with pytest.raises(ValidationError):
            Team.model_validate(raw | changes)


def test_optional_writer_is_draft_only() -> None:
    raw = tomllib.loads(sample_config(writer=True))
    team = Team.model_validate(raw)
    assert team.assign("writer").capabilities == ("draft.write",)
    draft = Handoff.model_validate(
        dict(
            schema_version=1,
            task=TASK,
            result=dict(
                schema_version=1, kind="Draft", task_id="11", agent_id="writer", text="Draft"
            ),
        )
    )
    team.check_handoff("writer", draft)
    with pytest.raises(ValueError, match="unexpected result"):
        team.check_handoff("writer", proposal())
    writer = raw["agents"][-1]
    writer["enabled"] = False
    disabled = Team.model_validate(raw)
    with pytest.raises(ValueError, match="disabled"):
        disabled.assign("writer")
    with pytest.raises(ValueError, match="disabled"):
        disabled.check_handoff("writer", draft)
    writer["capabilities"].append("scratch.patch")
    with pytest.raises(ValidationError):
        Team.model_validate(raw)


def proposal() -> Handoff:
    return Handoff.model_validate(dict(schema_version=1, task=TASK, result=CANDIDATE))


def test_plan_and_candidate() -> None:
    team = Team.from_toml(sample_config())
    plan = Handoff.model_validate(
        dict(
            schema_version=1,
            task=TASK,
            result=dict(
                schema_version=1,
                task_id="11",
                agent_id="coordinator",
                kind="WorkPlan",
                next_role="developer",
                reason="in scope",
            ),
        )
    )
    team.check_handoff("coordinator", plan)
    team.check_handoff("developer", proposal())
    with pytest.raises(ValueError, match="unexpected result"):
        team.check_handoff("reviewer", proposal())


@pytest.mark.parametrize(("agent", "kind"), [("reviewer", "ReviewVerdict"), ("qa", "QAVerdict")])
def test_independent_verdicts(agent: str, kind: str) -> None:
    team = Team.from_toml(sample_config())
    verdict: dict[str, Any] = dict(
        schema_version=1,
        task_id="11",
        candidate_id="A",
        agent_id=agent,
        kind=kind,
        verdict="pass",
        evidence=["stable ties"],
    )
    raw = dict(schema_version=1, task=TASK, candidate=CANDIDATE, result=verdict)
    team.check_handoff(agent, Handoff.model_validate(raw))
    invalid: list[dict[str, object]] = [
        dict(candidate=None),
        dict(candidate=CANDIDATE | dict(base_ref="other")),
        dict(candidate=CANDIDATE | dict(task_id="other")),
        dict(result=verdict | dict(candidate_id="B")),
        dict(result=verdict | dict(task_id="12")),
        dict(result=verdict | dict(agent_id="developer")),
        dict(result=verdict | dict(evidence=[])),
        dict(result=verdict | dict(command="echo")),
    ]
    for changes in invalid:
        with pytest.raises(ValidationError):
            Handoff.model_validate(raw | changes)


def test_owner_decisions() -> None:
    raw = dict(schema_version=1, task_id="11", actor="owner", decision_id="D1")
    Approval.model_validate(raw | dict(action="authorize"))
    for action in ("accept", "request_changes"):
        Approval.model_validate(raw | dict(action=action, candidate_id="A"))
        with pytest.raises(ValidationError):
            Approval.model_validate(raw | dict(action=action))
    for actor in ("coordinator", "developer", "reviewer", "qa", "writer"):
        with pytest.raises(ValidationError):
            Approval.model_validate(raw | dict(action="accept", actor=actor, candidate_id="A"))
