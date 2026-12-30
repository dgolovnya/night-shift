"""Deterministic, simulated records for the offline demo. No live adapter."""

from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from nightshift.contracts import (
    Approval,
    Candidate,
    Contract,
    QAVerdict,
    ReviewVerdict,
    RoleResult,
    Task,
    WorkPlan,
)

REVISION: Final = "sample-v1"
START: Final = datetime(2026, 1, 1, 22, tzinfo=UTC)
STOP: Final = START + timedelta(hours=9)


class Effort(Contract):
    """Simulated active minutes, excluding waits, and the per-task USD cost."""

    coordinator: int
    developer: int
    reviewer: int
    qa: int
    usd_cents: int | None

    @property
    def duration(self) -> timedelta:
        return timedelta(minutes=self.coordinator + self.developer + self.reviewer + self.qa)


class ImportRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    id: Literal[7]


class Lookup(Contract):
    requested: Literal["missing"] = "missing"
    cache: tuple[str, ...] = ("local",)
    registry: tuple[str, ...]
    rows: tuple[ImportRow, ...] = (ImportRow(id=7),)
    imported: tuple[ImportRow, ...]


class Recording(Contract):
    source: Literal["simulated"] = "simulated"
    task: Task
    approval: Approval
    replies: tuple[RoleResult, ...]
    effort: Effort
    lookup: Lookup | None = None


def _task(task_id: str) -> Task:
    criteria = {
        "11": "Sort by priority with stable ties.",
        "12": "Import row 7 using only the approved missing profile.",
        "13": "Summarize empty input without dividing by zero.",
    }
    if task_id not in criteria:
        raise ValueError("unknown fixture")
    return Task(schema_version=1, task_id=task_id, base_ref=REVISION, criteria=(criteria[task_id],))


def _authorization(task_id: str) -> Approval:
    return Approval(
        schema_version=1,
        decision_id=f"sample-v1-{task_id}",
        actor="owner",
        task_id=task_id,
        action="authorize",
    )


def require_authorization(task: Task, approval: Approval, *, mode: str) -> None:
    if mode != "offline-demo" or task != _task(task.task_id):
        raise ValueError("fixture requires offline-demo and a known sample-v1 task")
    if approval != _authorization(task.task_id):
        raise ValueError("missing fixture authorization")


def _change(task_id: str, candidate_id: str, check: str, effort: Effort) -> Recording:
    task = _task(task_id)
    return Recording(
        schema_version=1,
        task=task,
        approval=_authorization(task_id),
        effort=effort,
        replies=(
            WorkPlan(
                schema_version=1,
                task_id=task_id,
                kind="WorkPlan",
                agent_id="coordinator",
                next_role="developer",
                reason=task.criteria[0],
            ),
            Candidate(
                schema_version=1,
                task_id=task_id,
                kind="Candidate",
                agent_id="developer",
                base_ref=REVISION,
                candidate_id=candidate_id,
                patch_ref=f"patch-{candidate_id}",
                checks=(check,),
            ),
            ReviewVerdict(
                schema_version=1,
                task_id=task_id,
                kind="ReviewVerdict",
                agent_id="reviewer",
                candidate_id=candidate_id,
                verdict="pass",
                evidence=(f"review-{candidate_id}",),
            ),
            QAVerdict(
                schema_version=1,
                task_id=task_id,
                kind="QAVerdict",
                agent_id="qa",
                candidate_id=candidate_id,
                verdict="pass",
                evidence=(check,),
            ),
        ),
    )


def correction() -> Recording:
    """Pinned correction of A, admitted only via an owner request on issue 11."""
    return _change(
        "11",
        "B",
        "all-tied",
        Effort(schema_version=1, coordinator=2, developer=10, reviewer=4, qa=4, usd_cents=30),
    )


def replay(
    *,
    mode: str,
    revision: str = REVISION,
    stale_cache: bool = False,
    missing_cost: bool = False,
    revoked: bool = False,
) -> tuple[Recording, ...]:
    """Build one immutable batch. The registry check is a single recorded observation."""
    if mode != "offline-demo" or revision != REVISION:
        raise ValueError("fixture requires offline-demo and sample-v1")
    if revoked is not False:
        raise ValueError("fixture authorization revoked")
    task = _task("12")
    approval = _authorization("12")
    registry = ("local", "missing") if stale_cache is True else ("local",)
    imported: tuple[ImportRow, ...] = ()
    if "missing" in registry:
        require_authorization(task, approval, mode=mode)
        imported = (ImportRow(id=7),)
    return (
        _change(
            "11",
            "A",
            "stable-ties",
            Effort(schema_version=1, coordinator=2, developer=10, reviewer=4, qa=4, usd_cents=30),
        ),
        Recording(
            schema_version=1,
            task=task,
            approval=approval,
            replies=(),
            lookup=Lookup(schema_version=1, registry=registry, imported=imported),
            effort=Effort(
                schema_version=1,
                coordinator=1,
                developer=0,
                reviewer=0,
                qa=0,
                usd_cents=None if missing_cost else 5,
            ),
        ),
        _change(
            "13",
            "C",
            "empty-summary",
            Effort(schema_version=1, coordinator=1, developer=6, reviewer=3, qa=2, usd_cents=20),
        ),
    )
