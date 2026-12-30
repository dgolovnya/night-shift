import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from threading import Barrier

import pytest

from nightshift.contracts import Team, sample_config
from nightshift.ledger import Lease, Ledger, Refused
from nightshift.replay import START, STOP, replay
from nightshift.workflow import run_issue

TEAM = Team.from_toml(sample_config())
SORT, PROFILE, SUMMARY = replay(mode=TEAM.mode)

_PROCESS = """
import os
import sys
from datetime import timedelta
from pathlib import Path
from nightshift.contracts import Team,sample_config
from nightshift.ledger import Ledger
from nightshift.replay import START,STOP,replay

team = Team.from_toml(sample_config())
rec = replay(mode=team.mode)[0]
crash = sys.argv[2] == "crash"
db=Ledger(Path(sys.argv[1]),clock=lambda: START if crash else START + timedelta(minutes=2))
lease=db.claim(team,rec,deadline=STOP)
def hook(event):
    print(event.agent_id,flush=True)
    if crash and event.agent_id=="reviewer":
        os._exit(17)
out=db.execute(lease,team,rec,after_commit=hook)
print(out.model_dump_json())
"""


def test_stable_sort_resumes_after_review(tmp_path: Path) -> None:
    db = tmp_path / "recovery.sqlite"
    cmd = [sys.executable, "-c", _PROCESS, str(db)]
    first = subprocess.run([*cmd, "crash"], capture_output=True, text=True, timeout=60)
    assert first.returncode == 17, first.stderr
    assert first.stdout.splitlines() == ["coordinator", "developer", "reviewer"]
    ledger = Ledger(db, clock=lambda: START)
    assert len(ledger.trace(TEAM, SORT)) == 3
    with pytest.raises(Refused, match="occupied"):
        ledger.claim(TEAM, SORT, deadline=STOP)
    second = subprocess.run(
        [*cmd, "resume"], capture_output=True, text=True, check=True, timeout=60
    )
    expected = run_issue(TEAM, SORT)
    assert second.stdout.splitlines() == ["qa", expected.model_dump_json()]
    assert ledger.trace(TEAM, SORT) == expected.events
    with pytest.raises(Refused):
        ledger.claim(TEAM, SORT, deadline=STOP)
    assert ledger.claim(TEAM, SUMMARY, deadline=STOP).thread_id == "sample-v1-13-1"


def test_competing_claimants(tmp_path: Path) -> None:
    path = tmp_path / "worker.sqlite"
    ready = Barrier(2)

    def contender(index: int) -> Lease | None:
        db = Ledger(path, clock=lambda: START)
        ready.wait(timeout=10)
        try:
            return db.claim(TEAM, (SORT, SUMMARY)[index], deadline=STOP)
        except Refused:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [lease for lease in pool.map(contender, (0, 1)) if lease]
    assert len(winners) == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone() == (1,)


def test_fenced_writes_and_original_deadline(tmp_path: Path) -> None:
    now = START
    db = Ledger(tmp_path / "ledger.sqlite", clock=lambda: now)
    old = db.claim(TEAM, SORT, deadline=STOP)
    with pytest.raises(Refused):
        with db.fenced(old) as conn:
            conn.execute("INSERT INTO events VALUES(?,1,'invalid')", (old.thread_id,))
            now += timedelta(minutes=1)
    assert not db.trace(TEAM, SORT)
    with pytest.raises(Refused):
        db.claim(TEAM, SORT, deadline=STOP + timedelta(minutes=1))
    new = db.claim(TEAM, SORT, deadline=STOP, ttl=timedelta(days=1))
    assert new.fence > old.fence and new.thread_id == old.thread_id and new.deadline == old.deadline
    with pytest.raises(Refused):
        db.release(old)
    with pytest.raises(Refused):
        db.execute(old, TEAM, SORT)
    now = STOP
    with pytest.raises(Refused):
        db.execute(new, TEAM, SORT)
    with pytest.raises(Refused):
        db.claim(TEAM, SORT, deadline=STOP + timedelta(days=1))
    assert not db.trace(TEAM, SORT)


def test_approved_inputs_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "ledger.sqlite"
    marker = "FAKE-CREDENTIAL-DO-NOT-STORE"
    monkeypatch.setenv("MODEL_API_KEY", marker)
    team = Team.from_toml(sample_config().replace('instructions = "', f'instructions = "{marker} '))
    db = Ledger(path, clock=lambda: START)
    lease = db.claim(team, SORT, deadline=STOP)
    with pytest.raises(Refused):
        db.execute(lease, TEAM, SORT)
    with pytest.raises(Refused):
        db.claim(team, PROFILE, deadline=STOP)
    assert db.execute(lease, team, SORT).status == "awaiting_owner"
    assert marker.encode() not in path.read_bytes()
    assert SORT.task.criteria[0].encode() not in path.read_bytes()


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE checkpoints SET version=99",
        "UPDATE checkpoints SET step=3",
        "UPDATE checkpoints SET candidate='B'",
        "UPDATE events SET event='malicious'",
        "PRAGMA user_version=2",
    ],
)
def test_bad_state_fails_closed(tmp_path: Path, sql: str) -> None:
    path = tmp_path / "ledger.sqlite"
    db = Ledger(path, clock=lambda: START)
    lease = db.claim(TEAM, SORT, deadline=STOP)
    db.execute(lease, TEAM, SORT)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(sql)
        conn.commit()
    with pytest.raises(Refused):
        db.trace(TEAM, SORT)
