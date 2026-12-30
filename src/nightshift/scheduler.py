"""Bounded in-memory scheduler for one simulated batch and one worker."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Lock
from typing import Literal

from pydantic import Field

from nightshift.contracts import Contract, Identifier, Team
from nightshift.replay import START, STOP, Effort, Lookup, Recording, replay, require_authorization
from nightshift.workflow import Outcome, run_issue


class Job(Contract):
    recording: Recording
    dependencies: tuple[Identifier, ...] = ()
    workspace: Identifier = "sample"
    max_attempts: int = Field(default=1, ge=1, le=540)
    max_minutes: int = Field(default=540, ge=0, le=540)
    budget_cents: int = Field(default=55, ge=0)

    @property
    def task_id(self) -> str:
        return self.recording.task.task_id


@dataclass
class Control:
    """Trusted in-memory controls and virtual clock for the current batch."""

    now: datetime = START
    deadline: datetime = STOP
    remaining_cents: int = 55
    paused: bool = False
    revoked: bool = False
    outage: bool = False

    def stop_reason(self) -> str | None:
        if self.revoked:
            return "Authorization revoked."
        if self.outage:
            return "Shared service unavailable."
        if self.paused:
            return "Batch paused."
        if self.now < START or self.now >= min(self.deadline, STOP):
            return "Outside authorized window."
        if self.remaining_cents <= 0:
            return "Shared budget exhausted."
        return None


class SharedFailure(Exception):
    """An infrastructure failure invalidates the entire batch."""


class TransientFailure(Exception):
    """Only a trusted temporary worker failure can trigger an additional attempt."""


class Attempt(Contract):
    event_id: Identifier
    started: datetime
    effort: Effort
    technical_retry: bool


class Decision(Contract):
    agent_id: Literal["coordinator"] = "coordinator"
    attempts: int
    elapsed_minutes: int
    decision: Literal["retry", "block"]
    reason: str


class Result(Contract):
    task_id: Identifier
    status: Literal["awaiting_owner", "blocked", "skipped", "imported"]
    attempts: tuple[Attempt, ...] = ()
    decisions: tuple[Decision, ...] = ()
    recovery: Literal["not_needed", "unresolved", "recovered", "interrupted"] = "not_needed"
    reason: str
    next_action: str
    outcome: Outcome | None = None
    imported_ids: tuple[int, ...] = ()


class Batch(Contract):
    source: Literal["simulated"] = "simulated"
    results: tuple[Result, ...]
    stop_reason: str | None


def _lookup_profile(lookup: Lookup) -> bool:
    return lookup.requested in lookup.registry


def _simulate_import(lookup: Lookup) -> tuple[int, ...]:
    return tuple(row.id for row in lookup.rows)


class Scheduler:
    """One instance owns a batch. Duplicate delivery reads its immutable result.

    Admission reserves the pinned sample effort for each attempt, including five
    cents for task 12 when its reported usage is intentionally unavailable.
    Unknown usage stays unknown in the attempt log. No money changes hands.
    """

    def __init__(
        self,
        team: Team,
        control: Control | None = None,
        *,
        runner: Callable[[Team, Recording], Outcome] | None = None,
        on_lookup: Callable[[], None] | None = None,
    ) -> None:
        self.team = team
        self.control = control or Control()
        self._runner = runner
        self._on_lookup = on_lookup
        self._lock = Lock()
        self._batch: Batch | None = None
        self._jobs: tuple[Job, ...] | None = None
        self._stop: str | None = None
        self.active: tuple[str, str] | None = None

    def run(self, jobs: tuple[Job, ...]) -> Batch:
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("The batch worker is busy.")
        try:
            if self._jobs is not None:
                if self._jobs != jobs or self._batch is None:
                    raise ValueError("This worker has already admitted a batch.")
                return self._batch
            pending: dict[str, Job] = {}
            for job in jobs:
                if pending.setdefault(job.task_id, job) != job:
                    raise ValueError("Conflicting input for the same task.")
            self._jobs = jobs
            results: dict[str, Result] = {}
            while pending and not self._stop:
                self._stop = self.control.stop_reason()
                if self._stop:
                    break
                for job in pending.values():
                    if not any(d in pending for d in job.dependencies):
                        break
                else:
                    for key in pending:
                        results[key] = self._skip(key, "Cyclic or unresolved dependency.")
                    break
                del pending[job.task_id]
                if any(
                    d not in results or results[d].status != "imported" for d in job.dependencies
                ):
                    results[job.task_id] = self._skip(job.task_id, "Dependency not satisfied.")
                    continue
                self.active = (job.task_id, job.workspace)
                try:
                    results[job.task_id] = self._execute(job)
                finally:
                    self.active = None
            self._batch = Batch(
                schema_version=1, results=tuple(results.values()), stop_reason=self._stop
            )
            return self._batch
        finally:
            self._lock.release()

    @staticmethod
    def _skip(key: str, reason: str) -> Result:
        return Result(
            schema_version=1,
            task_id=key,
            status="skipped",
            reason=reason,
            next_action="Resolve prerequisites before a new admission.",
        )

    def _limits(self, job: Job, started: datetime, attempts: int, reservation: int) -> str | None:
        control = self.control
        duration = job.recording.effort.duration
        self._stop = control.stop_reason()
        if self._stop:
            return self._stop
        if attempts >= job.max_attempts:
            return "Attempt limit reached."
        if control.now + duration > started + timedelta(minutes=job.max_minutes):
            return "Task time limit reached."
        if (attempts + 1) * reservation > job.budget_cents:
            return "Task budget limit reached."
        if control.now + duration > min(control.deadline, STOP):
            self._stop = "Insufficient time before the deadline."
        elif reservation > control.remaining_cents:
            self._stop = "Insufficient shared budget."
        return self._stop

    def _execute(self, job: Job) -> Result:
        rec, key, control = job.recording, job.task_id, self.control
        started = control.now
        attempts: list[Attempt] = []
        decisions: list[Decision] = []

        def decide(action: Literal["retry", "block"], reason: str) -> None:
            now = control.now
            if attempts:
                now = max(now, attempts[-1].started + attempts[-1].effort.duration)
            elapsed = (now - started) // timedelta(minutes=1)
            decisions.append(
                Decision(
                    schema_version=1,
                    attempts=len(attempts),
                    elapsed_minutes=elapsed,
                    decision=action,
                    reason=reason,
                )
            )

        def result(
            status: Literal["awaiting_owner", "blocked", "imported"],
            reason: str,
            action: str,
            *,
            outcome: Outcome | None = None,
            imported_ids: tuple[int, ...] = (),
            recovery: Literal[
                "not_needed", "unresolved", "recovered", "interrupted"
            ] = "not_needed",
        ) -> Result:
            if status == "blocked":
                decide("block", reason)
            return Result(
                schema_version=1,
                task_id=key,
                status=status,
                attempts=tuple(attempts),
                decisions=tuple(decisions),
                recovery=recovery,
                reason=reason,
                next_action=action,
                outcome=outcome,
                imported_ids=imported_ids,
            )

        try:
            self.team.assign("coordinator")
            require_authorization(rec.task, rec.approval, mode=self.team.mode)
        except ValueError:
            self._stop = "Invalid batch authorization."
            return result("blocked", self._stop, "Verify scope and authorization.")
        if key != "12" and rec.lookup is not None:
            return result("blocked", "Unexpected profile lookup.", "Restore the task fixture.")
        fixture = next(r for r in replay(mode=self.team.mode) if r.task == rec.task)
        reservation = fixture.effort.usd_cents
        if reservation is None or rec.effort not in (
            fixture.effort,
            fixture.effort.model_copy(update={"usd_cents": None}),
        ):
            return result("blocked", "Unapproved resource estimate.", "Restore sample effort.")

        while True:
            denied = self._limits(job, started, len(attempts), reservation)
            if denied:
                return result("blocked", denied, "Review the run limits before resuming.")
            if attempts:
                decide("retry", "Temporary failure and another attempt fits all limits.")
            attempts.append(
                Attempt(
                    schema_version=1,
                    event_id=f"{key}-attempt-{len(attempts) + 1}",
                    started=control.now,
                    effort=rec.effort,
                    technical_retry=bool(attempts),
                )
            )
            try:
                if key == "12":
                    baseline = fixture.lookup
                    if baseline is None:
                        raise SharedFailure
                    recovered = baseline.model_copy(
                        update={"registry": ("local", "missing"), "imported": baseline.rows}
                    )
                    if rec.lookup is None or rec.lookup not in (baseline, recovered) or rec.replies:
                        return result("blocked", "Invalid registry snapshot.", "Restore fixtures.")
                    found = _lookup_profile(rec.lookup)
                    if self._on_lookup is not None:
                        self._on_lookup()
                    try:
                        require_authorization(rec.task, rec.approval, mode=self.team.mode)
                    except ValueError:
                        self._stop = "Authorization revoked."
                    denied = self._stop or self._limits(
                        job, started, len(attempts) - 1, reservation
                    )
                    if denied:
                        return result(
                            "blocked",
                            denied,
                            "Verify authorization before import.",
                            recovery="interrupted",
                        )
                    if not found:
                        return result(
                            "blocked",
                            "Profile missing after one registry lookup.",
                            "Supply or authorize the requested profile.",
                            recovery="unresolved",
                        )
                    return result(
                        "imported",
                        "One registry lookup restored the exact profile.",
                        "Inspect the simulated import of row 7.",
                        recovery="recovered",
                        imported_ids=_simulate_import(rec.lookup),
                    )

                outcome = (self._runner or run_issue)(self.team, rec)
                if outcome.status == "blocked":
                    return result(
                        "blocked",
                        outcome.reason or "Verification failed.",
                        "Resolve the failed check.",
                        outcome=outcome,
                    )
                return result(
                    "awaiting_owner",
                    "Independent review and QA passed.",
                    "Review the candidate and accept or request changes.",
                    outcome=outcome,
                )
            except TransientFailure:
                if key == "12":
                    return result(
                        "blocked",
                        "Registry check unavailable.",
                        "Verify the registry.",
                        recovery="interrupted",
                    )
            except SharedFailure:
                self._stop = "Shared service unavailable."
                return result("blocked", self._stop, "Restore the shared service.")
            finally:
                control.now += rec.effort.duration
                control.remaining_cents = max(0, control.remaining_cents - reservation)
