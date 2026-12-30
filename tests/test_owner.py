import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Literal

import pytest
from pydantic import ValidationError

from nightshift.contracts import Candidate, Team, sample_config
from nightshift.ledger import Ledger, Refused
from nightshift.outbox import Delivery, FakeDestination
from nightshift.owner import NEXT_CLOSE, NEXT_OPEN, ControlDecision, Decision, OwnerGate, Ticket
from nightshift.replay import START, STOP, correction, replay
from nightshift.workflow import Event, run_issue

TEAM = Team.from_toml(sample_config())
A, _, C = replay(mode=TEAM.mode)
B = correction()


def ready(tmp_path: Path, remaining: int = 30) -> tuple[OwnerGate, Ticket]:
    db = Ledger(tmp_path / "gate.sqlite", clock=lambda: START, remaining_cents=remaining)
    db.execute(db.claim(TEAM, A, deadline=STOP), TEAM, A)
    gate = OwnerGate(db, TEAM)
    return gate, gate.inspect(A)


def request(ticket: Ticket, change: Literal["all-tied", "export"] = "all-tied") -> Decision:
    return Decision(
        schema_version=1,
        mode="offline-demo",
        actor="owner",
        decision_id="fixture-return-A",
        ticket=ticket,
        action="request_changes",
        change=change,
    )


def accept(ticket: Ticket) -> Decision:
    return Decision(
        schema_version=1,
        mode="offline-demo",
        actor="owner",
        decision_id=f"fixture-accept-{ticket.candidate_id}",
        ticket=ticket,
        action="accept",
    )


def test_change_request_enqueues_once(tmp_path: Path) -> None:
    gate, ticket = ready(tmp_path)
    assert ticket.candidate_id == "A"
    original = gate.ledger.trace(TEAM, A)
    assert gate.decide(A, request(ticket)) == "queued"
    with pytest.raises(Refused):
        gate.decide(A, request(ticket))
    assert gate.pickup() is None
    gate = OwnerGate(Ledger(gate.ledger.path, clock=lambda: NEXT_OPEN), TEAM)
    b = gate.pickup()
    assert b and b.status == "awaiting_owner"
    assert b.task_id == "11" and b.candidate and b.candidate.candidate_id == "B"
    assert b.candidate.checks == ("all-tied",)
    assert b.events[2].evidence == ("review-B",) and b.events[3].evidence == ("all-tied",)
    assert all(e.candidate_id == "B" for e in b.events[1:])
    assert gate.pickup() is None
    assert gate.ledger.trace(TEAM, A) == original
    assert gate.ledger.trace(TEAM, B) == b.events
    with pytest.raises(Refused):
        gate.decide(B, accept(ticket))
    b_ticket = gate.inspect(B)
    assert b_ticket.scope != ticket.scope
    assert gate.decide(B, accept(b_ticket)) == "accepted"
    with pytest.raises(Refused):
        gate.decide(B, accept(b_ticket))
    with closing(sqlite3.connect(gate.ledger.path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM attempts WHERE task='11'").fetchone() == (2,)
        assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone() == (2,)
        assert conn.execute("SELECT remaining FROM controls").fetchone() == (0,)


def test_changed_candidate_needs_fresh_evidence(tmp_path: Path) -> None:
    gate, ticket = ready(tmp_path)
    with pytest.raises(Refused):
        gate.inspect(B)
    with pytest.raises(Refused):
        gate.ledger.claim(TEAM, B, deadline=NEXT_CLOSE)
    assert run_issue(TEAM, B).status == "blocked"
    gate.decide(A, request(ticket))
    gate.ledger.clock = lambda: NEXT_OPEN
    stale = B.model_copy(update={"replies": (*B.replies[:2], *A.replies[2:])})
    with pytest.raises(Refused):
        gate.ledger.claim(TEAM, stale, deadline=NEXT_CLOSE)
    lease = gate.ledger.claim(TEAM, B, deadline=NEXT_CLOSE)
    with pytest.raises(Refused):
        gate.ledger.execute(lease, TEAM, stale)
    with pytest.raises(Refused):
        gate.decide(A, accept(ticket))
    with pytest.raises(Refused):
        gate.inspect(B)


def test_owner_only_and_independent_work(tmp_path: Path) -> None:
    gate, ticket = ready(tmp_path)
    lease = gate.ledger.claim(TEAM, C, deadline=STOP)
    with pytest.raises(Refused):
        gate.inspect(C)
    gate.ledger.execute(lease, TEAM, C)
    wrong = gate.inspect(C)
    with pytest.raises(Refused):
        gate.decide(A, accept(wrong))
    for field, value in (("actor", "developer"), ("mode", "live"), ("action", "authorize")):
        with pytest.raises(ValidationError):
            gate.decide(A, accept(ticket).model_copy(update={field: value}))
    with pytest.raises(Refused):
        gate.decide(A, accept(ticket).model_copy(update={"change": "export"}))
    with pytest.raises(ValidationError):
        gate.decide(A, request(ticket).model_copy(update={"change": "unknown"}))
    with pytest.raises(ValidationError):
        gate.decide(A, accept(ticket).model_copy(update={"extra_scope": "export"}))
    assert gate.decide(A, accept(ticket)) == "accepted"
    with pytest.raises(Refused):
        gate.decide(C, accept(wrong).model_copy(update={"decision_id": "fixture-accept-A"}))
    assert gate.decide(C, accept(wrong)) == "accepted"


@pytest.mark.parametrize(
    ("remaining", "change", "expected"),
    [
        (29, "all-tied", "budget_approval_required"),
        (30, "export", "scope_approval_required"),
    ],
)
def test_rework_requires_approval_for_expansion(
    tmp_path: Path, remaining: int, change: Literal["all-tied", "export"], expected: str
) -> None:
    gate, ticket = ready(tmp_path, remaining)
    restarted = OwnerGate(Ledger(gate.ledger.path, clock=lambda: STOP, remaining_cents=999), TEAM)
    assert restarted.decide(A, request(ticket, change)) == expected
    restarted.ledger.clock = lambda: NEXT_OPEN
    assert restarted.pickup() is None
    with pytest.raises(Refused):
        restarted.ledger.claim(TEAM, B, deadline=NEXT_CLOSE)
    with restarted.ledger.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone() == (1,)


@pytest.mark.parametrize("action", ["pause", "revoke"])
def test_batch_stop_persists(tmp_path: Path, action: Literal["pause", "revoke"]) -> None:
    gate, ticket = ready(tmp_path)
    gate.decide(A, request(ticket))
    lease = gate.ledger.claim(TEAM, C, deadline=STOP)
    stop = ControlDecision(
        schema_version=1,
        mode="offline-demo",
        actor="owner",
        decision_id="fixture-control",
        scope=ticket.scope,
        action=action,
    )
    gate.control(A, stop)
    with pytest.raises(Refused):
        Delivery(gate.ledger, FakeDestination(tmp_path / "paused.sqlite")).admit(
            "new", TEAM, C, deadline=STOP
        )
    with pytest.raises(Refused):
        gate.control(A, stop)
    with pytest.raises(Refused):
        gate.ledger.execute(lease, TEAM, C)
    fresh = OwnerGate(Ledger(gate.ledger.path, clock=lambda: NEXT_OPEN), TEAM)
    with pytest.raises(Refused):
        fresh.pickup()


def test_expiry_and_permission_change(tmp_path: Path) -> None:
    gate, ticket = ready(tmp_path)
    gate.decide(A, request(ticket))
    gate.ledger.clock = lambda: NEXT_CLOSE - timedelta(minutes=19)
    with pytest.raises(Refused, match="Insufficient time"):
        gate.pickup()
    gate.ledger.clock = lambda: NEXT_CLOSE
    with pytest.raises(Refused):
        gate.pickup()
    with pytest.raises(Refused):
        gate.ledger.claim(TEAM, B, deadline=NEXT_CLOSE + timedelta(days=1))
    other = OwnerGate(gate.ledger, Team.from_toml(sample_config(writer=True)))
    with pytest.raises(Refused):
        other.pickup()


def test_interrupted_rework_resumes_without_repeating_earlier_steps(tmp_path: Path) -> None:
    gate, ticket = ready(tmp_path)
    gate.decide(A, request(ticket))
    gate.ledger.clock = lambda: NEXT_OPEN
    lease = gate.ledger.claim(TEAM, B, deadline=NEXT_CLOSE)

    def after(event: Event) -> None:
        if event.agent_id == "reviewer":
            raise TimeoutError

    with pytest.raises(TimeoutError):
        gate.ledger.execute(lease, TEAM, B, after_commit=after)
    assert len(gate.ledger.trace(TEAM, B)) == 3
    with pytest.raises(Refused):
        gate.inspect(B)
    restarted = OwnerGate(
        Ledger(gate.ledger.path, clock=lambda: NEXT_OPEN + timedelta(minutes=2)), TEAM
    )
    result = restarted.pickup()
    assert result and result.status == "awaiting_owner"
    assert len(restarted.ledger.trace(TEAM, B)) == 4
    assert restarted.pickup() is None


def test_rework_preserves_destination(tmp_path: Path) -> None:
    db = Ledger(tmp_path / "gate.sqlite", clock=lambda: START)
    fake = FakeDestination(tmp_path / "destination.sqlite")
    delivery = Delivery(db, fake)
    delivery.admit("initial", TEAM, A, deadline=STOP)
    delivery.execute(db.claim(TEAM, A, deadline=STOP), TEAM, A)
    gate = OwnerGate(db, TEAM)
    gate.decide(A, request(gate.inspect(A)))
    db.clock = lambda: NEXT_OPEN
    with pytest.raises(Refused):
        gate.pickup()
    with pytest.raises(Refused):
        delivery.admit("forged", TEAM, B, deadline=NEXT_CLOSE)
    result = gate.pickup(fake)
    assert result and isinstance(result.candidate, Candidate)
    assert result.candidate.candidate_id == "B" and fake.count() == 2
    assert gate.inspect(B).candidate_id == "B"


@pytest.mark.parametrize("shorter", [False, True])
def test_decisions_are_bound_to_admission(tmp_path: Path, shorter: bool) -> None:
    first, ticket = ready(tmp_path)
    other = Ledger(tmp_path / "other.sqlite", clock=lambda: START)
    deadline = STOP - timedelta(hours=1) if shorter else STOP
    other.execute(other.claim(TEAM, A, deadline=deadline), TEAM, A)
    gate = OwnerGate(other, TEAM)
    assert gate.inspect(A) != ticket
    for action in (accept(ticket), request(ticket)):
        with pytest.raises(Refused):
            gate.decide(A, action)
    for control in ("pause", "revoke"):
        with pytest.raises(Refused):
            gate.control(
                A,
                ControlDecision.model_validate(
                    dict(
                        schema_version=1,
                        mode="offline-demo",
                        actor="owner",
                        decision_id="fixture-action",
                        scope=ticket.scope,
                        action=control,
                    )
                ),
            )
    restart = OwnerGate(Ledger(first.ledger.path, clock=lambda: STOP), TEAM)
    assert restart.inspect(A) == ticket
    assert restart.decide(A, accept(ticket)) == "accepted"


def test_claimed_correction_still_needs_time(tmp_path: Path) -> None:
    gate, ticket = ready(tmp_path)
    gate.decide(A, request(ticket))
    gate.ledger.clock = lambda: NEXT_OPEN
    lease = gate.ledger.claim(TEAM, B, deadline=NEXT_CLOSE, ttl=timedelta(days=1))
    gate.ledger.clock = lambda: NEXT_CLOSE - timedelta(seconds=1)
    with pytest.raises(Refused, match="Insufficient time"):
        gate.ledger.execute(lease, TEAM, B)
    gate.ledger.release(lease)
    fresh = OwnerGate(Ledger(gate.ledger.path, clock=gate.ledger.clock), TEAM)
    with pytest.raises(Refused, match="Insufficient time"):
        fresh.pickup()
    assert not fresh.ledger.trace(TEAM, B)
    with fresh.ledger.transaction() as db:
        assert db.execute("SELECT remaining FROM controls").fetchone() == (0,)


def test_resume_reserves_remaining_roles_only(tmp_path: Path) -> None:
    gate, ticket = ready(tmp_path)
    gate.decide(A, request(ticket))
    gate.ledger.clock = lambda: NEXT_OPEN
    lease = gate.ledger.claim(TEAM, B, deadline=NEXT_CLOSE)

    def interrupt_review(event: Event) -> None:
        if event.agent_id == "reviewer":
            raise TimeoutError

    with pytest.raises(TimeoutError):
        gate.ledger.execute(lease, TEAM, B, after_commit=interrupt_review)
    gate.ledger.clock = lambda: NEXT_CLOSE - timedelta(minutes=4)
    result = gate.pickup()
    assert result and result.status == "awaiting_owner"
