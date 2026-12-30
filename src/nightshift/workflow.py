"""One simulated issue routed through an in-memory LangGraph with no write tools."""

from collections.abc import Callable
from contextvars import Context
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import TypeAdapter

from nightshift import sample_project
from nightshift.contracts import (
    Agent,
    Candidate,
    Contract,
    GitRevision,
    Handoff,
    QAVerdict,
    ReviewVerdict,
    RoleResult,
    Task,
    Team,
    WorkPlan,
)
from nightshift.replay import Recording, correction, replay, require_authorization

type Role = Literal["coordinator", "developer", "reviewer", "qa"]
_ROLES: tuple[Role, ...] = ("coordinator", "developer", "reviewer", "qa")
_REPLY = TypeAdapter(RoleResult)


@dataclass(frozen=True)
class RoleContext:
    """A fresh view containing only the assigned profile and the allowed input."""

    agent: Agent
    task: Task
    input: WorkPlan | Candidate | None


class Event(Contract):
    agent_id: Role
    result: Literal["passed", "blocked"]
    evidence: tuple[str, ...] = ()
    candidate_id: str | None = None
    git: GitRevision | None = None


class Outcome(Contract):
    source: Literal["simulated"] = "simulated"
    task_id: str
    status: Literal["blocked", "awaiting_owner"]
    events: tuple[Event, ...]
    candidate: Candidate | None
    reason: str | None


class _State(TypedDict):
    plan: WorkPlan | None
    candidate: Candidate | None
    events: tuple[Event, ...]
    reason: str | None


class _Node(Protocol):
    def __call__(self, state: _State) -> _State: ...


def _recorded_reply(context: RoleContext, reply: RoleResult) -> RoleResult:
    # Parse a fresh payload at the role boundary, including copied/injected test data.
    parsed = _REPLY.validate_python(reply.model_dump())
    if parsed.agent_id != context.agent.id or parsed.task_id != context.task.task_id:
        raise ValueError("foreign reply")
    return parsed


def run_issue(
    team: Team,
    recording: Recording,
    *,
    revision: GitRevision | None = None,
    security_blocker: bool = False,
) -> Outcome:
    """Run the four fixed steps. Authorization, revision and blocker are controller inputs."""
    initial = _State(plan=None, candidate=None, events=(), reason=None)
    return _run_graph(
        team, recording, initial, revision=revision, security_blocker=security_blocker
    )


def _run_graph(
    team: Team,
    recording: Recording,
    initial: _State,
    *,
    revision: GitRevision | None = None,
    security_blocker: bool = False,
    checkpoint: Callable[[_State], None] | None = None,
    rework: bool = False,
    before_step: Callable[[_State], None] | None = None,
) -> Outcome:
    """Only the trusted checkpoint adapter supplies a non-empty initial state."""
    task = recording.task
    require_authorization(task, recording.approval, mode=team.mode)
    if task.task_id == "12" or recording.lookup is not None:
        raise ValueError("profile checks belong to the scheduler")
    if revision is not None:
        revision = GitRevision.model_validate(revision.model_dump())
    trusted = correction() if rework else next(r for r in replay(mode=team.mode) if r.task == task)

    def node(role: Role) -> _Node:
        index = _ROLES.index(role)

        def evaluate(state: _State) -> _State:
            candidate = state["candidate"]
            events = state["events"]
            evidence: tuple[str, ...] = ()

            def block(reason: str) -> _State:
                event = Event(schema_version=1, agent_id=role, result="blocked")
                return {**state, "events": (*events, event), "reason": reason}

            try:
                profile = team.assign(role)
                if role == "developer":
                    context = RoleContext(profile, task, state["plan"])
                else:
                    context = RoleContext(profile, task, candidate)
                reply = _recorded_reply(context, recording.replies[index])
                handoff = Handoff(schema_version=1, task=task, result=reply, candidate=candidate)
                team.check_handoff(role, handoff)
            except (ValueError, IndexError):
                return block("Missing or invalid role handoff.")

            # Recorded agents cannot grant permissions or pick the expected patch or evidence.
            expected = trusted.replies[index]
            if isinstance(expected, (Candidate, ReviewVerdict, QAVerdict)):
                expected = expected.model_copy(update={"git": revision})
            if isinstance(reply, (ReviewVerdict, QAVerdict)) and reply.verdict == "fail":
                return block("Independent check rejected the candidate.")
            if reply != expected:
                return block("Unexpected candidate or missing proof.")
            if isinstance(reply, WorkPlan):
                state = {**state, "plan": reply}
            elif isinstance(reply, Candidate):
                state = {**state, "candidate": reply, "plan": None}
            elif isinstance(reply, (ReviewVerdict, QAVerdict)):
                if security_blocker:
                    return block("Security blocker requires review.")
                if isinstance(reply, QAVerdict):
                    if candidate is None or not sample_project.regression_passes(
                        candidate.patch_ref, candidate.checks[0]
                    ):
                        return block("Regression check failed.")
                evidence = reply.evidence
            frozen = state["candidate"]
            event = Event(
                schema_version=1,
                agent_id=role,
                result="passed",
                evidence=evidence,
                candidate_id=frozen.candidate_id if frozen else None,
                git=frozen.git if frozen else None,
            )
            return {**state, "events": (*events, event)}

        def step(state: _State) -> _State:
            if before_step is not None:
                before_step(state)
            updated = evaluate(state)
            if checkpoint is not None:
                checkpoint(updated)
            return updated

        return step

    def execute() -> Outcome:
        # Never inherit an outer LangChain callback or an environment-enabled tracer.
        with tracing_context(enabled=False, parent=False):
            graph = StateGraph(_State)
            graph.add_conditional_edges(START, _route)
            for role in _ROLES:
                graph.add_node(role, node(role))
                graph.add_conditional_edges(role, _route)
            state = graph.compile().invoke(initial)
        return Outcome(
            schema_version=1,
            task_id=task.task_id,
            status="blocked" if state["reason"] else "awaiting_owner",
            events=state["events"],
            candidate=state["candidate"],
            reason=state["reason"],
        )

    return Context().run(execute)


def _route(state: _State) -> str:
    if state["reason"] or len(state["events"]) == len(_ROLES):
        return END
    return _ROLES[len(state["events"])]
