import sqlite3
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from threading import Event

import pytest

from nightshift.contracts import Team, sample_config
from nightshift.ledger import Ledger, Refused, operation_key
from nightshift.outbox import Delivery, FakeDestination, Fault, Reconcile, Response
from nightshift.replay import START, STOP, replay
from nightshift.workflow import run_issue

TEAM = Team.from_toml(sample_config())
SORT, _, SUMMARY = replay(mode=TEAM.mode)


@pytest.fixture
def delivery(tmp_path: Path) -> Delivery:
    ledger = Ledger(tmp_path / "ledger.sqlite", clock=lambda: START)
    fake = FakeDestination(tmp_path / "remote.sqlite")
    delivery = Delivery(ledger, fake)
    delivery.admit("first", TEAM, SORT, deadline=STOP)
    return delivery


def test_duplicate_inputs_share_one_attempt(delivery: Delivery) -> None:
    ledger = delivery.ledger
    lease = ledger.claim(TEAM, SORT, deadline=STOP)
    for key in ("first", "second", "second"):
        assert delivery.admit(key, TEAM, SORT, deadline=STOP) == lease.thread_id
    with pytest.raises(Refused):
        delivery.admit("first", TEAM, SUMMARY, deadline=STOP)
    with pytest.raises(Refused):
        delivery.admit("first", TEAM, SORT, deadline=STOP + timedelta(days=1))
    assert delivery.execute(lease, TEAM, SORT) == run_issue(TEAM, SORT)
    assert delivery.admit("third", TEAM, SORT, deadline=STOP) == lease.thread_id
    with pytest.raises(Refused):
        ledger.claim(TEAM, SORT, deadline=STOP)
    assert delivery.destination.count() == 1
    with ledger.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM deliveries").fetchone() == (3,)
        assert db.execute("SELECT status,sends FROM outbox").fetchall() == [("delivered", 1)]


@pytest.mark.parametrize("point", ["before_dispatch", "before_send", "before_receipt"])
def test_crash_and_receipt_reconciliation(delivery: Delivery, point: Fault) -> None:
    ledger = delivery.ledger
    lease = ledger.claim(TEAM, SORT, deadline=STOP)

    def crash(stage: Fault) -> None:
        if stage == point:
            raise TimeoutError

    with pytest.raises(TimeoutError):
        delivery.execute(lease, TEAM, SORT, fault=crash)
    assert len(ledger.trace(TEAM, SORT)) == 3
    with pytest.raises(Refused, match="receipt required"):
        ledger.execute(lease, TEAM, SORT)
    ledger.release(lease)
    restarted = Ledger(ledger.path, clock=lambda: START + timedelta(minutes=1))
    fresh = restarted.claim(TEAM, SORT, deadline=STOP)
    resumed = Delivery(restarted, FakeDestination(delivery.destination.path))
    with pytest.raises(Refused):
        delivery.dispatch(lease)
    if point == "before_send":
        for _ in range(2):
            with pytest.raises(Reconcile):
                resumed.execute(fresh, TEAM, SORT)
        assert not resumed.destination.count()
    else:
        sent = resumed.dispatch(fresh)
        assert resumed.dispatch(fresh) == sent
        assert (
            resumed.destination.receipt(operation_key(fresh, resumed.destination.identity)) == sent
        )
        assert resumed.execute(fresh, TEAM, SORT) == run_issue(TEAM, SORT)
        assert resumed.destination.count() == 1


@pytest.mark.parametrize("response", ["policy", "security", "acceptance", "qa", "uncertain"])
def test_never_retry_non_transient(delivery: Delivery, response: Response) -> None:
    lease = delivery.ledger.claim(TEAM, SORT, deadline=STOP)
    with pytest.raises(Refused):
        delivery.execute(lease, TEAM, SORT, response=response)
    with pytest.raises(Refused):
        delivery.execute(lease, TEAM, SORT)
    assert delivery.destination.count() == 0
    with delivery.ledger.transaction() as db:
        assert db.execute("SELECT sends FROM outbox").fetchone() == (1,)


@pytest.mark.parametrize("variant", ["success", "expire", "fail"])
def test_single_transient_retry(delivery: Delivery, variant: str) -> None:
    lease = delivery.ledger.claim(TEAM, SORT, deadline=STOP)
    with pytest.raises(Refused, match="One retry"):
        delivery.execute(lease, TEAM, SORT, response="transient")
    if variant == "success":
        result = delivery.execute(lease, TEAM, SORT)
        assert result.status == "awaiting_owner" and delivery.destination.count() == 1
    else:
        if variant == "expire":
            delivery.ledger.clock = lambda: STOP
        with pytest.raises(Refused):
            delivery.execute(lease, TEAM, SORT, response="transient")
        with pytest.raises(Refused):
            delivery.dispatch(lease)
        assert delivery.destination.count() == 0
    with closing(sqlite3.connect(delivery.ledger.path)) as db:
        assert db.execute("SELECT sends FROM outbox").fetchone() == (
            1 if variant == "expire" else 2,
        )


def test_wrong_destination(delivery: Delivery, tmp_path: Path) -> None:
    wrong = Delivery(delivery.ledger, FakeDestination(tmp_path / "wrong.sqlite"))
    with pytest.raises(Refused):
        wrong.admit("new", TEAM, SORT, deadline=STOP)
    lease = delivery.ledger.claim(TEAM, SORT, deadline=STOP)
    with pytest.raises(Refused):
        wrong.execute(lease, TEAM, SORT)
    assert wrong.destination.count() == 0


@pytest.mark.parametrize("retry", [False, True])
def test_destination_wait_past_deadline(
    delivery: Delivery, retry: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = delivery.ledger.claim(TEAM, SORT, deadline=STOP, ttl=STOP - START)
    if retry:
        with pytest.raises(Refused, match="One retry"):
            delivery.execute(lease, TEAM, SORT, response="transient")
    entering = Event()
    send = delivery.destination.send

    def observed(operation: str, response: Response, *, guard: Callable[[], None]) -> str | None:
        entering.set()
        return send(operation, response, guard=guard)

    monkeypatch.setattr(delivery.destination, "send", observed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with closing(sqlite3.connect(delivery.destination.path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            worker = pool.submit(delivery.execute, lease, TEAM, SORT)
            assert entering.wait(timeout=10)
            delivery.ledger.clock = lambda: STOP
            blocker.rollback()
        with pytest.raises(Refused, match="Stale lease"):
            worker.result(timeout=10)
    assert delivery.destination.count() == 0
    with delivery.ledger.transaction() as db:
        assert db.execute("SELECT status,sends FROM outbox").fetchone() == (
            "uncertain",
            2 if retry else 1,
        )


def test_destination_guard_rolls_back_uncommitted_effect(delivery: Delivery) -> None:
    guards = 0

    def expire() -> None:
        nonlocal guards
        guards += 1
        if guards == 2:
            raise Refused("expired")

    with pytest.raises(Refused, match="expired"):
        delivery.destination.send("operation", "ok", guard=expire)
    assert delivery.destination.count() == 0


def test_lost_acknowledgement_cross_process(delivery: Delivery) -> None:
    child = """
import sys,os
from pathlib import Path
from nightshift.contracts import Team,sample_config
from nightshift.outbox import Delivery,FakeDestination
from nightshift.ledger import Ledger
from nightshift.replay import START,STOP,replay

team=Team.from_toml(sample_config())
rec=replay(mode=team.mode)[0]
db=Ledger(Path(sys.argv[1]),clock=lambda:START)
d=Delivery(db,FakeDestination(Path(sys.argv[2])))
def crash(stage):
    if stage=="before_receipt":
        os._exit(17)
d.execute(db.claim(team,rec,deadline=STOP),team,rec,fault=crash)
"""
    db = delivery.ledger
    child_result = subprocess.run(
        [sys.executable, "-c", child, str(db.path), str(delivery.destination.path)],
        timeout=60,
        capture_output=True,
    )
    assert child_result.returncode == 17, child_result.stderr
    assert delivery.destination.count() == 1
    db.clock = lambda: START + timedelta(minutes=2)
    fresh = db.claim(TEAM, SORT, deadline=STOP)
    assert delivery.execute(fresh, TEAM, SORT) == run_issue(TEAM, SORT)
    assert delivery.destination.count() == 1
