"""Synthetic-only owner decisions over a verified, durable review checkpoint."""

import sqlite3
from contextvars import Context
from datetime import timedelta
from hashlib import sha256
from typing import Annotated, Literal, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context
from pydantic import Field

from nightshift.contracts import Contract, Identifier, Team
from nightshift.ledger import Lease, Ledger, Refused, _identity
from nightshift.outbox import Delivery, FakeDestination
from nightshift.replay import START as NIGHT_START
from nightshift.replay import STOP, Recording, correction, replay
from nightshift.workflow import Outcome

NEXT_OPEN = NIGHT_START + timedelta(days=1)
NEXT_CLOSE = STOP + timedelta(days=1)


class Ticket(Contract):
    thread_id: Identifier
    scope: Identifier
    task_id: Identifier
    candidate_id: Identifier


class _FixtureAction(Contract):
    mode: Literal["offline-demo"]
    actor: Literal["owner"]
    decision_id: Annotated[str, Field(pattern=r"^fixture-[a-zA-Z0-9_-]{1,60}$")]


class Decision(_FixtureAction):
    ticket: Ticket
    action: Literal["accept", "request_changes"]
    change: Literal["all-tied", "export"] | None = None


class ControlDecision(_FixtureAction):
    scope: Identifier
    action: Literal["pause", "revoke"]


class _Gate(TypedDict):
    ticket: str
    resumed: str | None


def _wait(state: _Gate) -> _Gate:
    # Pure interrupt node. An interrupted or repeated node cannot mutate the ledger.
    return {"ticket": state["ticket"], "resumed": interrupt(state["ticket"])}


def _gate(ticket: Ticket, decision: Decision | None = None) -> Ticket:
    """Rebuild the interrupt from trusted references only, including after a restart."""

    def invoke() -> Ticket:
        with tracing_context(enabled=False, parent=False):
            graph = StateGraph(_Gate)
            graph.add_node("owner", _wait)
            graph.add_edge(START, "owner")
            graph.add_edge("owner", END)
            runner = graph.compile(checkpointer=InMemorySaver())
            state = runner.invoke(
                _Gate(ticket=ticket.model_dump_json(), resumed=None),
                config={"configurable": {"thread_id": ticket.thread_id}},
            )
            pending = Ticket.model_validate_json(state["__interrupt__"][0].value)
            if pending != ticket:
                raise Refused("Unexpected owner interrupt.")
            if decision is not None:
                resumed = runner.invoke(
                    Command(resume=decision.model_dump_json()),
                    config={"configurable": {"thread_id": ticket.thread_id}},
                )
                if Decision.model_validate_json(resumed["resumed"]) != decision:
                    raise Refused("Unexpected resume decision.")
            return pending

    return Context().run(invoke)


def _request_id(action: _FixtureAction) -> str:
    return sha256(action.decision_id.encode()).hexdigest()


class OwnerGate:
    """The ledger pins the remaining correction allowance on initial setup."""

    def __init__(self, ledger: Ledger, team: Team) -> None:
        self.ledger = ledger
        self.team = team

    def _ticket(self, db: sqlite3.Connection, recording: Recording) -> Ticket:
        thread, scope = _identity(self.team, recording)
        attempt = db.execute(
            "SELECT scope,status,deadline FROM attempts WHERE thread=?", (thread,)
        ).fetchone()
        if not attempt or attempt[:2] != (scope, "awaiting_owner"):
            raise Refused("No current candidate waiting for the owner.")
        if db.execute(
            "SELECT 1 FROM decisions WHERE thread=? AND action IN ('accept','request_changes')",
            (thread,),
        ).fetchone():
            raise Refused("Candidate already decided.")
        state = self.ledger._load(db, thread, recording)
        self.ledger._require_receipt(db, Lease(thread, scope, attempt[2], 0))
        candidate = state["candidate"]
        if not candidate or len(state["events"]) != 4:
            raise Refused("Fresh review and QA are required.")
        return Ticket(
            schema_version=1,
            thread_id=thread,
            scope=self.ledger.admission(db, thread, scope),
            task_id=candidate.task_id,
            candidate_id=candidate.candidate_id,
        )

    def inspect(self, recording: Recording) -> Ticket:
        with self.ledger.transaction() as db:
            return _gate(self._ticket(db, recording))

    def decide(self, recording: Recording, decision: Decision) -> str:
        decision = Decision.model_validate(vars(decision))
        with self.ledger.transaction() as db:
            self.ledger._active(db)
            ticket = self._ticket(db, recording)
            if decision.ticket != ticket:
                raise Refused("Decision for a different candidate.")
            if (decision.action == "accept") != (decision.change is None):
                raise Refused("A change request must name the requested change.")
            _gate(ticket, decision)
            key = _request_id(decision)
            now = self.ledger._now()
            result = "accepted"
            if decision.action == "request_changes":
                remaining = db.execute("SELECT remaining FROM controls WHERE slot=1").fetchone()[0]
                if ticket.candidate_id != "A" or decision.change != "all-tied":
                    result = "scope_approval_required"
                elif remaining < 30:
                    result = "budget_approval_required"
                elif now >= int(NEXT_CLOSE.timestamp() * 1_000_000):
                    result = "window_expired"
                else:
                    result = "queued"
            self._record(db, decision, ticket.thread_id, result)
            if result == "queued":
                target, _ = _identity(self.team, correction())
                db.execute(
                    "INSERT INTO rework VALUES(?,?,?,?,?,?,0)",
                    (
                        ticket.thread_id,
                        key,
                        target,
                        int(NEXT_OPEN.timestamp() * 1_000_000),
                        int(NEXT_CLOSE.timestamp() * 1_000_000),
                        correction().effort.usd_cents,
                    ),
                )
            return result

    def _record(
        self, db: sqlite3.Connection, decision: _FixtureAction, thread: str, result: str
    ) -> None:
        if not isinstance(decision, (ControlDecision, Decision)):
            raise Refused("Unknown decision.")
        if not db.execute(
            "INSERT OR IGNORE INTO decisions VALUES(?,?,?,?,?,?)",
            (
                _request_id(decision),
                thread,
                decision.action,
                result,
                self.ledger._now(),
                decision.ticket.scope if isinstance(decision, Decision) else decision.scope,
            ),
        ).rowcount:
            raise Refused("Repeated decision.")

    def control(self, recording: Recording, decision: ControlDecision) -> None:
        decision = ControlDecision.model_validate(vars(decision))
        thread, scope = _identity(self.team, recording)
        with self.ledger.transaction() as db:
            if decision.scope != self.ledger.admission(db, thread, scope):
                raise Refused("Control outside authorized batch.")
            self._record(db, decision, thread, decision.action)
            if decision.action == "revoke":
                db.execute("UPDATE controls SET revoked=1")
            else:
                db.execute("UPDATE controls SET paused=1")
            db.execute("UPDATE lease SET thread=NULL,expires=0 WHERE slot=1")

    def pickup(self, destination: FakeDestination | None = None) -> Outcome | None:
        """One queue tick. No request or a finished attempt consumes no slot."""
        original = replay(mode=self.team.mode)[0]
        source, scope = _identity(self.team, original)
        target, _ = _identity(self.team, correction())
        with self.ledger.transaction() as db:
            self.ledger._active(db)
            row = db.execute(
                """SELECT a.scope,a.destination,b.status FROM rework r
                           JOIN attempts a ON a.thread=r.source
                           LEFT JOIN attempts b ON b.thread=r.target
                           WHERE r.source=? AND r.target=?""",
                (source, target),
            ).fetchone()
            if not row or row[2] in ("awaiting_owner", "blocked"):
                return None
            if row[:2] != (scope, destination.identity if destination else None):
                raise Refused("Original scope or destination changed.")
            if self.ledger.clock() < NEXT_OPEN:
                return None
        lease = self.ledger.claim(self.team, correction(), deadline=NEXT_CLOSE)
        if destination is not None:
            return Delivery(self.ledger, destination).execute(lease, self.team, correction())
        return self.ledger.execute(lease, self.team, correction())
