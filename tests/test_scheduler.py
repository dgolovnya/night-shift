from datetime import timedelta

import pytest

from nightshift import scheduler
from nightshift.contracts import Team, sample_config
from nightshift.replay import START, STOP, Lookup, Recording, replay
from nightshift.scheduler import Control, Job, Scheduler, SharedFailure, TransientFailure
from nightshift.workflow import Outcome, run_issue

TEAM = Team.from_toml(sample_config())
JOBS = tuple(Job(schema_version=1, recording=r) for r in replay(mode=TEAM.mode))
A, PROFILE, C = JOBS
RECOVERABLE = Job(schema_version=1, recording=replay(mode=TEAM.mode, stale_cache=True)[1])


def test_missing_profile_releases_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = Scheduler(TEAM)
    lookups = 0
    original = scheduler._lookup_profile

    def inspect(lookup: Lookup) -> bool:
        nonlocal lookups
        assert worker.active == ("12", "sample")
        lookups += 1
        return original(lookup)

    monkeypatch.setattr(scheduler, "_lookup_profile", inspect)
    jobs = (*JOBS, PROFILE, A)
    batch = worker.run(jobs)
    assert worker.active is None
    assert [r.task_id for r in batch.results] == ["11", "12", "13"]
    one, two, three = batch.results
    assert one.status == three.status == "awaiting_owner"
    assert two.status == "blocked" and two.recovery == "unresolved"
    assert len(two.attempts) == 1 and two.outcome is None and not two.imported_ids
    assert two.reason and two.next_action and two.decisions[0].decision == "block"
    assert two.decisions[0].elapsed_minutes == 1
    assert worker.run(jobs) == batch and lookups == 1
    assert worker.control.now == START + timedelta(minutes=33)


def test_unexpected_lookup_blocks_only_the_invalid_job() -> None:
    record = Recording(**{**A.recording.model_dump(), "lookup": PROFILE.recording.lookup})
    jobs = (Job(schema_version=1, recording=record), C)
    worker = Scheduler(TEAM)
    batch = worker.run(jobs)
    bad, good = batch.results
    assert bad.status == "blocked" and not bad.attempts and not bad.imported_ids
    assert bad.reason == "Unexpected profile lookup." and bad.next_action
    assert good.task_id == "13" and good.status == "awaiting_owner"
    assert good.attempts[0].started == START
    assert worker.run(jobs) == batch and worker.active is None
    assert worker.control.remaining_cents == 35
    assert worker.control.now == START + timedelta(minutes=12)


def test_exact_profile_recovered(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = Scheduler(TEAM)
    calls = 0
    original = scheduler._simulate_import

    def inspect(lookup: Lookup) -> tuple[int, ...]:
        nonlocal calls
        calls += 1
        return original(lookup)

    monkeypatch.setattr(scheduler, "_simulate_import", inspect)
    dependent = C.model_copy(update={"dependencies": ("12",)})
    jobs = (dependent, RECOVERABLE, RECOVERABLE)
    batch = worker.run(jobs)
    assert worker.run(jobs) == batch and calls == 1
    imported, child = batch.results
    assert imported.status == "imported" and imported.imported_ids == (7,)
    assert imported.recovery == "recovered" and child.status == "awaiting_owner"


@pytest.mark.parametrize("reason", ["revoked", "paused", "outage", "deadline", "remaining_cents"])
def test_revoked_batch_stops_intake(reason: str, monkeypatch: pytest.MonkeyPatch) -> None:
    control = Control()
    worker = Scheduler(TEAM, control)

    def interrupted(lookup: Lookup) -> bool:
        assert worker.active == ("12", "sample")
        setattr(
            control,
            reason,
            control.now if reason == "deadline" else 0 if reason == "remaining_cents" else True,
        )
        return True

    monkeypatch.setattr(scheduler, "_lookup_profile", interrupted)
    monkeypatch.setattr(scheduler, "_simulate_import", lambda _: pytest.fail("unexpected import"))
    batch = worker.run((A, RECOVERABLE, C))
    assert batch.stop_reason and [r.task_id for r in batch.results] == ["11", "12"]
    assert batch.results[1].recovery == "interrupted" and not batch.results[1].imported_ids
    assert worker.active is None


def test_dependencies_and_empty_batch() -> None:
    assert Scheduler(TEAM).run(()).results == ()
    dep = C.model_copy(update={"dependencies": ("12",)})
    for jobs in [
        (dep,),
        (dep, PROFILE),
        (dep, PROFILE.model_copy(update={"dependencies": ("13",)})),
    ]:
        batch = Scheduler(TEAM).run(jobs)
        assert any(
            r.task_id == "13" and r.status == "skipped" and not r.attempts for r in batch.results
        )
    assert (
        Scheduler(TEAM).run((A, dep.model_copy(update={"dependencies": ("11",)}))).results[1].status
        == "skipped"
    )


def test_workspace_ownership_and_shared_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = Scheduler(TEAM)

    def compete(team: Team, recording: Recording) -> Outcome:
        assert worker.active == ("11", "sample")
        with pytest.raises(RuntimeError, match="busy"):
            worker.run((C,))
        raise SharedFailure

    monkeypatch.setattr(scheduler, "run_issue", compete)
    batch = worker.run(JOBS)
    assert len(batch.results) == 1 and batch.stop_reason and worker.active is None


@pytest.mark.parametrize(
    ("limits", "control", "expected"),
    [
        ({}, Control(), "Attempt limit"),
        ({"max_attempts": 2, "max_minutes": 39}, Control(remaining_cents=60), "Task time limit"),
        ({"max_attempts": 2, "budget_cents": 59}, Control(remaining_cents=60), "Task budget"),
        ({"max_attempts": 2, "budget_cents": 60}, Control(remaining_cents=59), "shared budget"),
        (
            {"max_attempts": 2, "budget_cents": 60},
            Control(remaining_cents=60, deadline=START + timedelta(minutes=39)),
            "deadline",
        ),
        ({"max_attempts": 2, "budget_cents": 60}, Control(remaining_cents=60), "Temporary failure"),
    ],
)
def test_coordinator_retry_bounds(
    limits: dict[str, int], control: Control, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = run_issue
    calls = 0

    def transient(team: Team, recording: Recording) -> Outcome:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TransientFailure
        return original(team, recording)

    monkeypatch.setattr(scheduler, "run_issue", transient)
    batch = Scheduler(TEAM, control).run((A.model_copy(update=limits),))
    res = batch.results[0]
    decision = res.decisions[0]
    assert decision.agent_id == "coordinator" and decision.elapsed_minutes == 20
    assert decision.attempts == 1 and expected in decision.reason
    if expected == "Temporary failure":
        assert res.status == "awaiting_owner" and decision.decision == "retry"
        assert res.attempts[1].technical_retry and calls == 2
    else:
        assert res.status == "blocked" and decision.decision == "block" and calls == 1


@pytest.mark.parametrize(
    "control",
    [Control(paused=True), Control(now=STOP), Control(revoked=True), Control(remaining_cents=0)],
)
def test_shared_stop_before_first_item(control: Control) -> None:
    batch = Scheduler(TEAM, control).run(JOBS)
    assert batch.stop_reason and not batch.results


def test_local_limit_releases_slot_and_unknown_usage_stays_unknown() -> None:
    unknown = Job(schema_version=1, recording=replay(mode=TEAM.mode, missing_cost=True)[1])
    worker = Scheduler(TEAM)
    batch = worker.run((A.model_copy(update={"max_minutes": 1}), unknown, C))
    assert [r.status for r in batch.results] == ["blocked", "blocked", "awaiting_owner"]
    assert not batch.results[0].attempts
    assert batch.results[1].attempts[0].effort.usd_cents is None
    assert worker.control.remaining_cents == 30
