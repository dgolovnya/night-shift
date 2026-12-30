"""One simulated review delivery, with a durable receipt at a separate local destination."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import uuid4

from nightshift import workspace
from nightshift.contracts import Team
from nightshift.ledger import Lease, Ledger, Refused, _identity, operation_key, receipt_key
from nightshift.replay import Recording, correction, replay
from nightshift.workflow import Event, Outcome

type Response = Literal["ok", "transient", "policy", "security", "acceptance", "qa", "uncertain"]
type Fault = Literal["before_dispatch", "before_send", "before_receipt"]


class Reconcile(Refused):
    """The operation may have happened. Do not retry without a receipt."""


class FakeDestination:
    """A local test double, with an identity that survives a process restart."""

    def __init__(self, path: Path) -> None:
        self.path = workspace._local(path)
        with self._transaction() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                db.execute("CREATE TABLE endpoint(id TEXT PRIMARY KEY)")
                db.execute("INSERT INTO endpoint VALUES(?)", (uuid4().hex,))
                db.execute("CREATE TABLE effects(operation TEXT PRIMARY KEY, receipt TEXT UNIQUE)")
            self.identity = self._identity(db)

    @staticmethod
    def _identity(db: sqlite3.Connection) -> str:
        rows = db.execute("SELECT id FROM endpoint LIMIT 2").fetchall()
        if len(rows) != 1 or not isinstance(rows[0][0], str):
            raise Refused("Unrecognized offline destination.")
        return rows[0][0]

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        for suffix in ("", "-journal", "-wal", "-shm"):
            target = workspace._local(self.path.with_name(self.path.name + suffix))
            if target.exists() and (not target.is_file() or target.stat().st_nlink != 1):
                raise Refused("Use a regular local destination.")
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
            # Acquire the full lock before validating the clock. A reader must not
            # delay the commit while upgrading a deferred writer lock.
            db.execute("BEGIN EXCLUSIVE")
            if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view')"
            ).fetchone():
                raise Refused("Unexpected database objects.")
            if hasattr(self, "identity") and self.identity != self._identity(db):
                raise Refused("Destination changed.")
            yield db
            db.commit()

    def receipt(self, operation: str) -> str | None:
        with self._transaction() as db:
            row = db.execute(
                "SELECT receipt FROM effects WHERE operation=?", (operation,)
            ).fetchone()
            if row and row[0] != receipt_key(operation, self.identity):
                raise Refused("Destination receipt mismatch.")
            return str(row[0]) if row else None

    def send(self, operation: str, response: Response, *, guard: Callable[[], None]) -> str | None:
        if response != "ok":
            return None
        receipt = receipt_key(operation, self.identity)
        with self._transaction() as db:
            guard()
            db.execute("INSERT OR IGNORE INTO effects VALUES(?,?)", (operation, receipt))
            guard()
        return self.receipt(operation)

    def count(self) -> int:
        with self._transaction() as db:
            return int(db.execute("SELECT count(*) FROM effects").fetchone()[0])


class Delivery:
    def __init__(self, ledger: Ledger, destination: FakeDestination) -> None:
        self.ledger = ledger
        self.destination = destination

    def admit(
        self, delivery_id: str, team: Team, recording: Recording, *, deadline: datetime
    ) -> str:
        """Register a delivery or return its existing logical attempt, even after closure."""
        if not delivery_id.strip():
            raise Refused("Missing delivery identity.")
        if recording == correction():
            raise Refused("Use the existing owner request for rework.")
        key = sha256(delivery_id.encode()).hexdigest()
        thread, scope = _identity(team, recording)
        until = int(deadline.timestamp() * 1_000_000)
        with self.ledger.transaction() as db:
            self.ledger._active(db)
            existing = db.execute(
                "SELECT thread FROM deliveries WHERE delivery=?", (key,)
            ).fetchone()
            if existing and existing != (thread,):
                raise Refused("Delivery already assigned.")
            row = db.execute(
                "SELECT scope, deadline, destination FROM attempts WHERE thread=?", (thread,)
            ).fetchone()
            if row is None:
                if until <= self.ledger._now():
                    raise Refused("Execution window expired.")
                db.execute(
                    """INSERT INTO attempts(thread,task,scope,deadline,status,destination)
                              VALUES(?,?,?,?,'running',?)""",
                    (thread, recording.task.task_id, scope, until, self.destination.identity),
                )
                db.execute("INSERT INTO checkpoints VALUES(?,1,0,NULL,NULL)", (thread,))
            elif row != (scope, until, self.destination.identity):
                raise Refused("Delivery does not match the authorized attempt.")
            db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,?)", (key, thread))
        return thread

    def _operation(self, db: sqlite3.Connection, lease: Lease) -> str:
        if self.ledger._destination(db, lease) != self.destination.identity:
            raise Refused("Wrong review destination.")
        return operation_key(lease, self.destination.identity)

    def _reviewed(self, db: sqlite3.Connection, lease: Lease) -> str:
        op = self._operation(db, lease)
        task = db.execute("SELECT task FROM attempts WHERE thread=?", (lease.thread_id,)).fetchone()
        records = (correction(),) if lease.thread_id.endswith("-2") else replay(mode="offline-demo")
        for recording in records:
            if task == (recording.task.task_id,) and recording.lookup is None:
                state = self.ledger._load(db, lease.thread_id, recording)
                if len(state["events"]) == 3 and not state["reason"]:
                    return op
        raise Refused("Verified review required.")

    def dispatch(
        self,
        lease: Lease,
        *,
        response: Response = "ok",
        fault: Callable[[Fault], None] | None = None,
    ) -> str:
        """Send once or reconcile. An unknown outcome never becomes a retry signal."""
        if fault:
            fault("before_dispatch")
        with self.ledger.fenced(lease) as db:
            op = self._reviewed(db, lease)
            row = db.execute(
                "SELECT status, sends, receipt FROM outbox WHERE thread=? AND operation=?",
                (lease.thread_id, op),
            ).fetchone()
            if not row:
                raise Refused("No review intent.")
            status, sends, receipt = row
            if status == "delivered":
                self.ledger._require_receipt(db, lease)
                return str(receipt)
            if status == "uncertain":
                proof = self.destination.receipt(op)
                if proof is None:
                    raise Reconcile("Delivery uncertain. Reconcile before continuing.")
                self._ack(db, op, proof)
                return proof
            if (status, sends) not in (("ready", 0), ("transient", 1)) or receipt is not None:
                raise Refused("Delivery cannot be retried.")
            db.execute(
                "UPDATE outbox SET status='uncertain', sends=sends+1 WHERE operation=?", (op,)
            )
        # A crash beyond this point leaves a committed uncertain intent. Re-entry
        # can only query the destination until positive proof exists.
        if fault:
            fault("before_send")
        with self.ledger.fenced(lease) as db:
            if (
                self._reviewed(db, lease) != op
                or not db.execute(
                    "SELECT 1 FROM outbox WHERE operation=? AND status='uncertain' AND sends=?",
                    (op, sends + 1),
                ).fetchone()
            ):
                raise Refused("Delivery state changed.")
            proof = self.destination.send(op, response, guard=lambda: self.ledger._check(db, lease))
            if fault:
                fault("before_receipt")
            if proof is not None:
                self._ack(db, op, proof)
                return proof
            if response == "uncertain":
                raise Reconcile("Delivery uncertain. Reconcile before continuing.")
            retry = response == "transient" and sends == 0
            db.execute(
                "UPDATE outbox SET status=? WHERE operation=?",
                ("transient" if retry else "denied", op),
            )
        if retry:
            raise Refused("Confirmed transient failure. One retry permitted.")
        raise Refused("Delivery blocked. No retry permitted.")

    def _ack(self, db: sqlite3.Connection, op: str, proof: str) -> None:
        if proof != receipt_key(op, self.destination.identity):
            raise Refused("Unrecognized receipt.")
        db.execute("UPDATE outbox SET status='delivered', receipt=? WHERE operation=?", (proof, op))

    def execute(
        self,
        lease: Lease,
        team: Team,
        recording: Recording,
        *,
        response: Response = "ok",
        fault: Callable[[Fault], None] | None = None,
        after_commit: Callable[[Event], None] | None = None,
    ) -> Outcome:
        with self.ledger.fenced(lease) as db:
            self._operation(db, lease)

        def deliver() -> None:
            self.dispatch(lease, response=response, fault=fault)

        return self.ledger.execute(
            lease, team, recording, before_qa=deliver, after_commit=after_commit
        )
