"""Offline SQLite checkpoint adapter and application ledger for one worker slot.

The graph state is a prefix of a pinned replay. Store canonical references,
never model messages or pickled objects. A resumed worker reconstructs its
input from the approved fixture and checks the prefix against the event ledger.
"""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from nightshift import workspace
from nightshift.contracts import Candidate, QAVerdict, ReviewVerdict, Team, WorkPlan
from nightshift.replay import START, STOP, Recording, correction, replay
from nightshift.workflow import Event, Outcome, _run_graph, _State

_SCHEMA = (
    """CREATE TABLE attempts(
        thread TEXT PRIMARY KEY, task TEXT NOT NULL, scope TEXT NOT NULL,
        deadline INTEGER NOT NULL, status TEXT NOT NULL)""",
    """CREATE TABLE lease(
        slot INTEGER PRIMARY KEY CHECK(slot=1), thread TEXT REFERENCES attempts,
        fence INTEGER NOT NULL, expires INTEGER NOT NULL)""",
    "INSERT INTO lease VALUES (1,NULL,0,0)",
    """CREATE TABLE checkpoints(
        thread TEXT PRIMARY KEY REFERENCES attempts, version INTEGER NOT NULL,
        step INTEGER NOT NULL, candidate TEXT, patch TEXT)""",
    """CREATE TABLE events(
        thread TEXT REFERENCES attempts, step INTEGER, event TEXT NOT NULL,
        PRIMARY KEY(thread,step))""",
)

_OUTBOX = (
    """CREATE TABLE deliveries(
        delivery TEXT PRIMARY KEY, thread TEXT NOT NULL REFERENCES attempts)""",
    """CREATE TABLE outbox(
        thread TEXT PRIMARY KEY REFERENCES attempts, operation TEXT UNIQUE NOT NULL,
        status TEXT NOT NULL, sends INTEGER NOT NULL CHECK(sends BETWEEN 0 AND 2),
        receipt TEXT)""",
)

_OWNER = (
    """CREATE TABLE controls(
        slot INTEGER PRIMARY KEY CHECK(slot=1), paused INTEGER NOT NULL,
        revoked INTEGER NOT NULL, remaining INTEGER NOT NULL CHECK(remaining>=0))""",
    """CREATE TABLE decisions(
        request TEXT PRIMARY KEY, thread TEXT NOT NULL REFERENCES attempts,
        action TEXT NOT NULL, result TEXT NOT NULL, at INTEGER NOT NULL)""",
    """CREATE TABLE rework(
        source TEXT PRIMARY KEY REFERENCES attempts, request TEXT UNIQUE REFERENCES decisions,
        target TEXT NOT NULL UNIQUE, opens INTEGER NOT NULL, deadline INTEGER NOT NULL,
        cost INTEGER NOT NULL, started INTEGER NOT NULL)""",
)


class Refused(RuntimeError):
    """Fixed diagnostics for unavailable or inconsistent durable state."""


@dataclass(frozen=True)
class Lease:
    thread_id: str
    scope: str
    deadline: int
    fence: int


def _identity(team: Team, recording: Recording) -> tuple[str, str]:
    if recording.lookup is not None or recording not in (*replay(mode=team.mode), correction()):
        raise Refused("Only approved offline candidate fixtures are supported.")
    # Identity stays fixed on a changed input, so it cannot silently start a new attempt.
    thread = f"sample-v1-{recording.task.task_id}-{2 if recording == correction() else 1}"
    digest = sha256(team.model_dump_json().encode())
    digest.update(recording.model_dump_json().encode())
    return thread, digest.hexdigest()


def _prefix(recording: Recording, count: int, blocked: bool) -> _State:
    """Materialize typed data from the package, never from arbitrary disk payloads."""
    if type(count) is not int or not 0 <= count <= 4 or (blocked and not count):
        raise Refused("Invalid graph checkpoint.")
    events: list[Event] = []
    candidate = None
    plan = None
    for reply in recording.replies[:count]:
        if reply.agent_id == "writer":
            raise Refused("Unknown checkpoint role.")
        if blocked and len(events) == count - 1:
            events.append(Event(schema_version=1, agent_id=reply.agent_id, result="blocked"))
            break
        if isinstance(reply, WorkPlan):
            plan = reply
        elif isinstance(reply, Candidate):
            candidate = reply
            plan = None
        events.append(
            Event(
                schema_version=1,
                agent_id=reply.agent_id,
                result="passed",
                evidence=reply.evidence if isinstance(reply, (ReviewVerdict, QAVerdict)) else (),
                candidate_id=candidate.candidate_id if candidate else None,
            )
        )
    return _State(
        plan=plan,
        candidate=candidate,
        events=tuple(events),
        reason="Blocked during verification." if blocked else None,
    )


class Ledger:
    def __init__(
        self, path: Path, *, clock: Callable[[], datetime], remaining_cents: int = 30
    ) -> None:
        self.path = workspace._local(path)
        self.clock = clock
        if type(remaining_cents) is not int or remaining_cents < 0:
            raise Refused("Invalid fixture correction allowance.")
        with self.transaction(initial=True) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                    raise Refused("Expected an empty ledger.")
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute("PRAGMA user_version=1")
            # Existing local v1 attempts remain standalone. Only new admitted
            # deliveries opt into the additional receipt gate.
            if not any(
                row[1] == "destination" for row in db.execute("PRAGMA table_info(attempts)")
            ):
                db.execute("ALTER TABLE attempts ADD COLUMN destination TEXT")
                for statement in _OUTBOX:
                    db.execute(statement)
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='controls'").fetchone():
                for statement in _OWNER:
                    db.execute(statement)
                # Never introduce new authority into a legacy attempt.
                budget = 0 if db.execute("SELECT 1 FROM attempts").fetchone() else remaining_cents
                db.execute("INSERT INTO controls VALUES(1,0,0,?)", (budget,))
            if not any(row[1] == "batch_id" for row in db.execute("PRAGMA table_info(controls)")):
                db.execute("ALTER TABLE controls ADD COLUMN batch_id TEXT")
                db.execute("UPDATE controls SET batch_id=? WHERE slot=1", (uuid4().hex,))
                db.execute("ALTER TABLE decisions ADD COLUMN admission TEXT")

    @staticmethod
    def admission(db: sqlite3.Connection, thread: str, scope: str) -> str:
        row = db.execute(
            """SELECT batch_id, deadline FROM attempts CROSS JOIN controls
               WHERE slot=1 AND thread=? AND scope=?""",
            (thread, scope),
        ).fetchone()
        if not row or not row[0]:
            raise Refused("Unrecognized batch admission.")
        return sha256(f"{row[0]}|{thread}|{scope}|{row[1]}".encode()).hexdigest()

    @staticmethod
    def _time_left(now: int, until: int, completed: int) -> None:
        effort = correction().effort
        minutes = (effort.coordinator, effort.developer, effort.reviewer, effort.qa)
        if now + sum(minutes[completed:]) * 60_000_000 > until:
            raise Refused("Insufficient time for the approved correction.")

    def _now(self) -> int:
        return int(self.clock().timestamp() * 1_000_000)

    @staticmethod
    def _active(db: sqlite3.Connection) -> None:
        controls = db.execute("SELECT paused,revoked FROM controls WHERE slot=1").fetchone()
        if controls != (0, 0):
            raise Refused("Batch revoked." if controls and controls[1] else "Batch paused.")

    @contextmanager
    def transaction(self, *, initial: bool = False) -> Iterator[sqlite3.Connection]:
        for suffix in ("", "-journal", "-wal", "-shm"):
            target = workspace._local(self.path.with_name(self.path.name + suffix))
            if target.exists() and (not target.is_file() or target.stat().st_nlink != 1):
                raise Refused("Use a regular local ledger.")
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version != 1 and not (initial and version == 0):
                raise Refused("Unsupported ledger version.")
            if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view')"
            ).fetchone():
                raise Refused("Unexpected database objects.")
            yield db
            db.commit()

    def claim(
        self,
        team: Team,
        recording: Recording,
        *,
        deadline: datetime,
        ttl: timedelta = timedelta(minutes=1),
    ) -> Lease:
        thread, scope = _identity(team, recording)
        with self.transaction() as db:
            self._active(db)
            now = self._now()
            until = int(deadline.timestamp() * 1_000_000)
            if until <= now or ttl <= timedelta(0):
                raise Refused("Execution window expired.")
            row = db.execute(
                "SELECT scope, deadline, status FROM attempts WHERE thread=?", (thread,)
            ).fetchone()
            if recording == correction():
                source, original_scope = _identity(team, replay(mode=team.mode)[0])
                authorization = db.execute(
                    """SELECT opens,r.deadline,cost,started,destination FROM rework r
                    JOIN attempts a ON a.thread=r.source
                    JOIN decisions d ON d.request=r.request AND d.thread=r.source
                    WHERE r.source=? AND r.target=? AND a.scope=? AND a.status='awaiting_owner'
                    AND d.result='queued' AND d.action='request_changes' AND d.admission=?""",
                    (source, thread, original_scope, self.admission(db, source, original_scope)),
                ).fetchone()
                opens = int((START + timedelta(days=1)).timestamp() * 1_000_000)
                closes = int((STOP + timedelta(days=1)).timestamp() * 1_000_000)
                cost = recording.effort.usd_cents
                if (
                    not authorization
                    or authorization[:4] != (opens, closes, cost, int(row is not None))
                    or now < opens
                    or until != closes
                ):
                    raise Refused("No eligible owner request in this window.")
                original = self._load(db, source, replay(mode=team.mode)[0])
                if not original["candidate"] or original["candidate"].candidate_id != "A":
                    raise Refused("Invalid rework source.")
                completed = len(self._load(db, thread, recording)["events"]) if row else 0
                self._time_left(now, until, completed)
                if row is None:
                    if not db.execute(
                        "UPDATE controls SET remaining=remaining-? WHERE remaining>=?", (cost, cost)
                    ).rowcount:
                        raise Refused("Budget expansion requires owner approval.")
                    db.execute("UPDATE rework SET started=1 WHERE target=?", (thread,))
            if row is None:
                db.execute(
                    "INSERT INTO attempts(thread,task,scope,deadline,status)"
                    " VALUES(?,?,?,?,'running')",
                    (thread, recording.task.task_id, scope, until),
                )
                db.execute("INSERT INTO checkpoints VALUES(?,1,0,NULL,NULL)", (thread,))
                if recording == correction():
                    db.execute(
                        "UPDATE attempts SET destination=? WHERE thread=?",
                        (authorization[4], thread),
                    )
            elif row != (scope, until, "running"):
                raise Refused("Attempt is terminal or its approved scope or deadline changed.")
            expires = min(until, now + ttl // timedelta(microseconds=1))
            claimed = db.execute(
                """UPDATE lease SET thread=?, fence=fence+1, expires=?
                WHERE slot=1 AND expires<=? RETURNING fence""",
                (thread, expires, now),
            ).fetchone()
            if not claimed:
                raise Refused("Worker slot occupied.")
            return Lease(thread, scope, until, claimed[0])

    def _check(self, db: sqlite3.Connection, lease: Lease) -> None:
        self._active(db)
        now = self._now()
        if not db.execute(
            """SELECT 1 FROM lease JOIN attempts USING(thread)
            WHERE thread=? AND scope=? AND deadline=? AND fence=?
              AND expires>? AND deadline>? AND status='running'""",
            (lease.thread_id, lease.scope, lease.deadline, lease.fence, now, now),
        ).fetchone():
            raise Refused("Stale lease or expired execution window.")

    @contextmanager
    def fenced(self, lease: Lease) -> Iterator[sqlite3.Connection]:
        """Guard an application write, including the final instant before commit."""
        with self.transaction() as db:
            self._check(db, lease)
            yield db
            self._check(db, lease)

    def release(self, lease: Lease) -> None:
        with self.transaction() as db:
            self._check(db, lease)
            db.execute("UPDATE lease SET thread=NULL,expires=0 WHERE slot=1")

    @staticmethod
    def _load(db: sqlite3.Connection, thread: str, recording: Recording) -> _State:
        row = db.execute(
            """SELECT version,step,candidate,patch,status,task
            FROM checkpoints JOIN attempts USING(thread) WHERE thread=?""",
            (thread,),
        ).fetchone()
        if not row or row[0] != 1 or row[5] != recording.task.task_id:
            raise Refused("Missing or incompatible checkpoint.")
        state = _prefix(recording, row[1], row[4] == "blocked")
        candidate = state["candidate"]
        refs = (candidate.candidate_id, candidate.patch_ref) if candidate else (None, None)
        events = db.execute(
            "SELECT step,event FROM events WHERE thread=? ORDER BY step LIMIT 5", (thread,)
        ).fetchall()
        expected = [(i, e.model_dump_json()) for i, e in enumerate(state["events"], 1)]
        status = "blocked" if state["reason"] else "awaiting_owner" if row[1] == 4 else "running"
        if row[2:4] != refs or events != expected or status != row[4]:
            raise Refused("Checkpoint and ledger disagree.")
        return state

    def trace(self, team: Team, recording: Recording) -> tuple[Event, ...]:
        thread, scope = _identity(team, recording)
        with self.transaction() as db:
            if db.execute("SELECT scope FROM attempts WHERE thread=?", (thread,)).fetchone() != (
                scope,
            ):
                raise Refused("Unrecognized attempt.")
            return self._load(db, thread, recording)["events"]

    def _save(self, lease: Lease, recording: Recording, state: _State) -> None:
        with self.transaction() as db:
            self._check(db, lease)
            thread = lease.thread_id
            previous = self._load(db, thread, recording)
            if len(previous["events"]) == 3:
                self._require_receipt(db, lease)
            events = state["events"]
            step = len(events)
            blocked = state["reason"] is not None
            expected = _prefix(recording, step, blocked)
            if (
                not events
                or previous["events"] != events[:-1]
                or events != expected["events"]
                or state["candidate"] != expected["candidate"]
            ):
                raise Refused("Unapproved or duplicate graph step.")
            candidate = state["candidate"]
            db.execute(
                "INSERT INTO events VALUES(?,?,?)", (thread, step, events[-1].model_dump_json())
            )
            db.execute(
                "UPDATE checkpoints SET step=?, candidate=?, patch=? WHERE thread=?",
                (
                    step,
                    candidate.candidate_id if candidate else None,
                    candidate.patch_ref if candidate else None,
                    thread,
                ),
            )
            self._check(db, lease)
            if step == 3 and not blocked:
                destination = self._destination(db, lease)
                if destination is not None:
                    db.execute(
                        "INSERT INTO outbox VALUES(?,?,'ready',0,NULL)",
                        (thread, operation_key(lease, destination)),
                    )
            if blocked or step == 4:
                status = "blocked" if blocked else "awaiting_owner"
                db.execute("UPDATE attempts SET status=? WHERE thread=?", (status, thread))
                db.execute("UPDATE lease SET thread=NULL,expires=0 WHERE slot=1")

    @staticmethod
    def _destination(db: sqlite3.Connection, lease: Lease) -> str | None:
        row = db.execute(
            "SELECT destination FROM attempts WHERE thread=?", (lease.thread_id,)
        ).fetchone()
        return str(row[0]) if row[0] is not None else None

    def _require_receipt(self, db: sqlite3.Connection, lease: Lease) -> None:
        destination = self._destination(db, lease)
        if destination is not None:
            operation = operation_key(lease, destination)
            if not db.execute(
                """SELECT 1 FROM outbox WHERE thread=? AND operation=?
                AND status='delivered' AND receipt=? AND sends BETWEEN 1 AND 2""",
                (lease.thread_id, operation, receipt_key(operation, destination)),
            ).fetchone():
                raise Refused("Review receipt required before QA.")

    def execute(
        self,
        lease: Lease,
        team: Team,
        recording: Recording,
        *,
        after_commit: Callable[[Event], None] | None = None,
        before_qa: Callable[[], None] | None = None,
    ) -> Outcome:
        """Continue a verified graph prefix. Hooks run strictly after durable writes."""
        if _identity(team, recording) != (lease.thread_id, lease.scope):
            raise Refused("Attempt scope changed.")
        with self.fenced(lease) as db:
            initial = self._load(db, lease.thread_id, recording)

        def guard(state: _State) -> None:
            with self.fenced(lease):
                self._time_left(self._now(), lease.deadline, len(state["events"]))

        def verify_delivery(state: _State) -> None:
            if len(state["events"]) == 3 and not state["reason"]:
                if recording == correction():
                    guard(state)
                if before_qa is not None:
                    before_qa()
                with self.fenced(lease) as db:
                    self._require_receipt(db, lease)

        def checkpoint(state: _State) -> None:
            self._save(lease, recording, state)
            if after_commit is not None:
                after_commit(state["events"][-1])
            verify_delivery(state)

        verify_delivery(initial)
        rework = recording == correction()
        if rework:
            guard(initial)
        return _run_graph(
            team,
            recording,
            initial,
            checkpoint=checkpoint,
            rework=rework,
            before_step=guard if rework else None,
        )


def operation_key(lease: Lease, destination: str) -> str:
    scope = f"review-v1|{lease.thread_id}|{lease.scope}|{lease.deadline}|{destination}"
    return sha256(scope.encode()).hexdigest()


def receipt_key(operation: str, destination: str) -> str:
    return sha256(f"received-v1|{destination}|{operation}".encode()).hexdigest()
