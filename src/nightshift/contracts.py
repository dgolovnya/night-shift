"""Versioned contracts for fixture data. No handler dispatches code."""

import tomllib
from importlib.resources import files
from typing import Annotated, Literal, NamedTuple, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator


def _array(value: object) -> object:
    # TOML arrays arrive as lists. Freeze them along with their parent record.
    return tuple(value) if isinstance(value, list) else value


type Array[T] = Annotated[tuple[T, ...], BeforeValidator(_array), Field(min_length=1)]
type Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")]
type Text = Annotated[str, Field(pattern=r"\S")]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Annotated[int, Field(ge=1, le=1)]

    @classmethod
    def from_toml(cls, source: str) -> Self:
        return cls.model_validate(tomllib.loads(source))


class Task(Contract):
    task_id: Identifier
    base_ref: Identifier
    criteria: Array[Text]


class _RoleResult(Contract):
    task_id: Identifier


class WorkPlan(_RoleResult):
    agent_id: Literal["coordinator"]
    kind: Literal["WorkPlan"]
    next_role: Literal["developer"]
    reason: Text


class GitRevision(Contract):
    """Offline reference to the complete, immutable revision under review."""

    repository: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]+/[a-zA-Z0-9_-][a-zA-Z0-9._-]*$")]
    base_ref: Identifier
    commit_sha: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


class Candidate(_RoleResult):
    agent_id: Literal["developer"]
    kind: Literal["Candidate"]
    candidate_id: Identifier
    base_ref: Identifier
    patch_ref: Identifier
    checks: Array[Text]
    git: GitRevision | None = None


class _Verdict(_RoleResult):
    candidate_id: Identifier
    verdict: Literal["pass", "fail"]
    evidence: Array[Text]
    git: GitRevision | None = None


class ReviewVerdict(_Verdict):
    agent_id: Literal["reviewer"]
    kind: Literal["ReviewVerdict"]


class QAVerdict(_Verdict):
    agent_id: Literal["qa"]
    kind: Literal["QAVerdict"]


class Draft(_RoleResult):
    agent_id: Literal["writer"]
    kind: Literal["Draft"]
    text: Text


type RoleResult = Annotated[
    WorkPlan | Candidate | ReviewVerdict | QAVerdict | Draft, Field(discriminator="kind")
]


class Handoff(Contract):
    task: Task
    candidate: Candidate | None = None
    result: RoleResult

    @model_validator(mode="after")
    def check_references(self) -> Self:
        if self.task.task_id != self.result.task_id:
            raise ValueError("result belongs to a different task")
        if isinstance(self.result, _Verdict):
            if not self.candidate or self.result.candidate_id != self.candidate.candidate_id:
                raise ValueError("verdict requires the same frozen candidate")
            candidate = self.candidate
            if self.result.git != candidate.git:
                raise ValueError("verdict requires the same Git revision")
        else:
            if self.candidate is not None:
                raise ValueError("only a verdict takes a candidate as input")
            if not isinstance(self.result, Candidate):
                return self
            candidate = self.result
        if (candidate.task_id, candidate.base_ref) != (self.task.task_id, self.task.base_ref):
            raise ValueError("candidate does not match task and base revision")
        if candidate.git is not None and candidate.git.base_ref != candidate.base_ref:
            raise ValueError("Git revision requires the same base")
        return self


class Approval(Contract):
    """Fixture owner decision. Authorization to run does not accept a candidate."""

    decision_id: Identifier
    actor: Literal["owner"]
    task_id: Identifier
    action: Literal["authorize", "accept", "request_changes"]
    candidate_id: Identifier | None = None

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        if (self.action == "authorize") != (self.candidate_id is None):
            raise ValueError("only acceptance and change requests require a candidate")
        return self


class _Profile(NamedTuple):
    handler: str
    skills: tuple[str, ...]
    capabilities: tuple[str, ...]
    output: type[_RoleResult]


# Only a reviewed code change can extend this registry. TOML cannot import a plugin.
_PROFILES = {
    "coordinator": _Profile(
        "batch.admitted",
        ("acceptance-check", "dependency-check"),
        ("task.read", "plan.propose"),
        WorkPlan,
    ),
    "developer": _Profile(
        "plan.accepted",
        ("minimal-patch", "unit-checks"),
        ("task.read", "fixture.read", "scratch.patch", "check.simulate"),
        Candidate,
    ),
    "reviewer": _Profile(
        "candidate.frozen",
        ("diff-review", "safety-review"),
        ("task.read", "candidate.read", "review.record"),
        ReviewVerdict,
    ),
    "qa": _Profile(
        "review.passed",
        ("regression-check", "acceptance-mapping"),
        ("task.read", "candidate.read", "check.simulate", "qa.record"),
        QAVerdict,
    ),
    "writer": _Profile("fixture.accepted", ("draft-summary",), ("draft.write",), Draft),
}


class Skill(Contract):
    id: Identifier

    @model_validator(mode="after")
    def check_skill(self) -> Self:
        if not any(self.id in profile.skills for profile in _PROFILES.values()):
            raise ValueError("unregistered skill")
        return self


class Agent(Contract):
    id: Identifier
    enabled: bool = True
    on: str
    skills: Array[Skill]
    capabilities: Array[str]
    instructions: Text
    stop_if: Text
    output: str

    @model_validator(mode="after")
    def check_profile(self) -> Self:
        profile = _PROFILES.get(self.id)
        if profile is None or self.on != profile.handler:
            raise ValueError("unregistered role or handler")
        if sorted(skill.id for skill in self.skills) != sorted(profile.skills):
            raise ValueError("supply each required role skill exactly once")
        if sorted(self.capabilities) != sorted(profile.capabilities):
            raise ValueError("capabilities must match the registered role")
        if self.output != profile.output.__name__:
            raise ValueError("incompatible role output")
        return self

    def output_schema(self) -> dict[str, object]:
        return _PROFILES[self.id].output.model_json_schema()


class Team(Contract):
    mode: Literal["offline-demo"]
    human_acceptance: Literal["owner"]
    agents: Array[Agent]

    @model_validator(mode="after")
    def check_agents(self) -> Self:
        if len({a.id for a in self.agents}) != len(self.agents):
            raise ValueError("duplicate agent ID")
        enabled = {a.id for a in self.agents if a.enabled}
        if not {"coordinator", "developer", "reviewer", "qa"} <= enabled:
            raise ValueError("all four core agents must be enabled")
        return self

    def assign(self, agent_id: str) -> Agent:
        for agent in self.agents:
            if agent.id == agent_id and agent.enabled:
                return agent
        raise ValueError("unknown or disabled agent")

    def check_handoff(self, assigned_id: str, handoff: Handoff) -> None:
        agent = self.assign(assigned_id)
        if agent.id != handoff.result.agent_id or agent.output != handoff.result.kind:
            raise ValueError("unexpected result for assigned agent")


def sample_config(*, writer: bool = False) -> str:
    """Use one packaged source for both the walkthrough and generated examples."""
    data = files("nightshift").joinpath("sample")
    source = data.joinpath("team.toml").read_text(encoding="utf-8")
    if writer:
        source += "\n" + data.joinpath("writer.toml").read_text(encoding="utf-8")
    return source
