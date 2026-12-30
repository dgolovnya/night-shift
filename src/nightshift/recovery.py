"""Disposable offline recovery scenarios. Only trusted, packaged Python runs in workers."""

import os
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast

from nightshift import workspace
from nightshift.contracts import Contract, Team
from nightshift.ledger import Ledger, Refused, _identity
from nightshift.outbox import Delivery, FakeDestination
from nightshift.owner import NEXT_CLOSE, NEXT_OPEN, ControlDecision, Decision, OwnerGate
from nightshift.replay import START, STOP, Recording, correction, replay
from nightshift.reporting import Report, Return, markdown, summarize
from nightshift.scheduler import Attempt, Batch, Control, Job, Result, Scheduler
from nightshift.workflow import Event, Outcome

type Scenario = Literal[
    "restart-after-review",
    "revoked",
    "expired-window",
    "rework",
    "scope-expansion",
    "budget-expansion",
]
_CRASH = 17


class Interrupted(Contract):
    thread_id: str
    task_id: Literal["11"] = "11"
    candidates: int
    reviews: int
    qa: int
    events: tuple[Event, ...]


class Trace(Contract):
    source: Literal["simulated"] = "simulated"
    scenario: Scenario
    run_id: str
    workers: tuple[int, ...]
    reason: str
    interrupted: Interrupted
    lookups: int
    effects: int
    corrections: int = 0
    duplicate_refused: bool = False
    report: Report | None
    next_report: Report | None = None


class _WorkerResult(Contract):
    trace: Trace
    request: Decision | None = None


def _team(config: Path) -> Team:
    workspace.check_versions()
    team = workspace.load_team(config)
    workspace.check_policy(config.parent)
    workspace.check_workspace(config.parent, team)
    if not workspace._local(config.parent / ".nightshift").is_dir():
        raise Refused("Missing local storage.")
    return team


def _crash(event: Event) -> None:
    if event.agent_id == "reviewer" and event.result == "passed":
        os._exit(_CRASH)


def _trace(ledger: Ledger, team: Team, a: Recording) -> Interrupted:
    events = ledger.trace(team, a)
    actors = [event.agent_id for event in events]
    return Interrupted(
        schema_version=1,
        thread_id=_identity(team, a)[0],
        candidates=actors.count("developer"),
        reviews=actors.count("reviewer"),
        qa=actors.count("qa"),
        events=events,
    )


def _resume(scenario: Scenario, delivery: Delivery, team: Team, control: Control) -> _WorkerResult:
    db = delivery.ledger
    records = replay(mode=team.mode)
    a = records[0]
    gate = OwnerGate(db, team)
    run_id = f"sample-v1-{scenario}"
    if [e.agent_id for e in db.trace(team, a)] != ["coordinator", "developer", "reviewer"]:
        raise Refused("Missing committed review.")
    if scenario == "expired-window":
        try:
            db.claim(team, a, deadline=STOP)
        except Refused:
            if control.now != STOP:
                raise
            return _WorkerResult(
                schema_version=1,
                trace=Trace(
                    schema_version=1,
                    scenario=scenario,
                    run_id=run_id,
                    workers=(os.getpid(),),
                    report=None,
                    interrupted=_trace(db, team, a),
                    lookups=0,
                    effects=delivery.destination.count(),
                    reason="Deadline expired after review. QA and later tasks did not start.",
                ),
            )
        raise Refused("Expired attempt was incorrectly admitted.")

    lookups = 0

    def profile_checked() -> None:
        nonlocal lookups
        lookups += 1
        if scenario == "revoked":
            gate.control(
                a,
                ControlDecision(
                    schema_version=1,
                    mode="offline-demo",
                    actor="owner",
                    action="revoke",
                    scope=gate.inspect(a).scope,
                    decision_id="fixture-stop-during-lookup",
                ),
            )
            control.revoked = True

    def execute(active: Team, recording: Recording) -> Outcome:
        delivery.admit(f"fixture-{recording.task.task_id}", active, recording, deadline=STOP)
        lease = db.claim(active, recording, deadline=STOP)
        return delivery.execute(lease, active, recording)

    # The scheduler accounts for the complete logical attempt from its original
    # start. The lease clock stays at the recovery instant until the remainder
    # of A is accounted for. The first 16 minutes never accrue a second time.
    resumed_at = control.now
    control.now = START
    db.clock = lambda: max(resumed_at, control.now)
    scheduler = Scheduler(team, control, runner=execute, on_lookup=profile_checked)
    batch = scheduler.run(tuple(Job(schema_version=1, recording=r) for r in records))
    resumed, *rest = batch.results
    if resumed.status != "awaiting_owner" or resumed.task_id != "11":
        raise Refused("Expected the interrupted candidate after QA.")
    resumed = resumed.model_copy(
        update={
            "recovery": "recovered",
            "reason": "Resumed from the committed review. QA passed without repeating review.",
        }
    )
    report = summarize(batch.model_copy(update={"results": (resumed, *rest)}), run_id)
    reason = batch.stop_reason or "A and C await the owner. Task 12 needs an authorized profile."
    request = None
    if scenario == "revoked":
        if not batch.stop_reason or len(batch.results) != 2:
            raise Refused("Invalid revoked run.")
        reason = "Owner revoked the batch during task 12. Task 13 did not start."
    if scenario in ("rework", "scope-expansion", "budget-expansion"):
        control.now = STOP
        request = Decision(
            schema_version=1,
            mode="offline-demo",
            actor="owner",
            ticket=gate.inspect(a),
            decision_id="fixture-return-A",
            action="request_changes",
            change="export" if scenario == "scope-expansion" else "all-tied",
        )
        result = gate.decide(a, request)
        reason = {
            "queued": "Correction queued for the next window.",
            "scope_approval_required": "Hold for owner approval. Export exceeds scope.",
            "budget_approval_required": "Hold for owner approval. Insufficient budget.",
        }[result]
    return _WorkerResult(
        schema_version=1,
        request=request,
        trace=Trace(
            schema_version=1,
            scenario=scenario,
            run_id=run_id,
            workers=(os.getpid(),),
            reason=reason,
            interrupted=_trace(db, team, a),
            lookups=lookups,
            effects=delivery.destination.count(),
            report=report,
        ),
    )


def _redeliver(previous: _WorkerResult, delivery: Delivery, team: Team) -> _WorkerResult:
    gate = OwnerGate(delivery.ledger, team)
    a = replay(mode=team.mode)[0]
    decision = previous.request
    if decision is None:
        raise Refused("Missing decision.")
    try:
        gate.decide(a, decision)
    except Refused:
        pass
    else:
        raise Refused("Decision was not deduplicated.")
    b = gate.pickup(delivery.destination)
    if gate.pickup(delivery.destination) is not None:
        raise Refused("Repeated correction.")
    trace = previous.trace
    next_report = None
    reason = trace.reason
    if b is not None:
        if gate.inspect(correction()).candidate_id != "B":
            raise Refused("Missing independent correction evidence.")
        attempt = Attempt(
            schema_version=1,
            event_id="11-attempt-2",
            started=NEXT_OPEN,
            effort=correction().effort,
            technical_retry=False,
        )
        revised = Result(
            schema_version=1,
            task_id="11",
            status=b.status,
            attempts=(attempt,),
            reason="Fresh review and QA passed.",
            next_action="Review B and decide.",
            outcome=b,
        )
        returned = Return(
            schema_version=1,
            request_id=decision.decision_id,
            at=STOP,
            task_id="11",
            candidate_id="A",
            actor="owner",
        )
        next_report = summarize(
            Batch(schema_version=1, results=(revised,), stop_reason=None),
            trace.run_id + "-next",
            start=STOP,
            end=NEXT_CLOSE,
            returns=(returned, returned),
        )
        reason = "One correction ran in the next window. Candidate B awaits the owner."
    with delivery.ledger.transaction() as db:
        count = db.execute("SELECT COUNT(*) FROM rework WHERE started=1").fetchone()[0]
    if (b is not None) != (trace.scenario == "rework") or count != int(b is not None):
        raise Refused("Unexpected correction count.")
    return _WorkerResult(
        schema_version=1,
        trace=trace.model_copy(
            update={
                "next_report": next_report,
                "reason": reason,
                "duplicate_refused": True,
                "workers": (*trace.workers, os.getpid()),
                "corrections": count,
                "effects": delivery.destination.count(),
            }
        ),
    )


def _worker() -> None:
    stage, scenario, raw_config, raw_directory = sys.argv[1:]
    config = Path(raw_config)
    team = _team(config)
    root = workspace._local(Path(raw_directory))
    if root.parent != config.parent / ".nightshift" or not root.name.startswith("recovery-"):
        raise Refused("Unexpected recovery location.")
    control = Control()
    if stage == "resume":
        control.now = STOP if scenario == "expired-window" else START + timedelta(minutes=16)
    elif stage == "pickup":
        control.now = NEXT_OPEN
    db = Ledger(
        root / "ledger.sqlite",
        clock=lambda: control.now,
        remaining_cents=29 if scenario == "budget-expansion" else 30,
    )
    destination = FakeDestination(root / "destination.sqlite")
    delivery = Delivery(db, destination)
    if stage == "interrupt":
        a = replay(mode=team.mode)[0]
        delivery.admit("fixture-11", team, a, deadline=STOP)
        lease = db.claim(team, a, deadline=STOP)
        delivery.execute(lease, team, a, after_commit=_crash)
        raise Refused("Expected a review interruption.")
    if stage == "resume":
        result = _resume(cast(Scenario, scenario), delivery, team, control)
    elif stage == "pickup":
        result = _redeliver(
            _WorkerResult.model_validate_json(sys.stdin.buffer.read()), delivery, team
        )
    else:
        raise Refused("Unknown recovery phase.")
    print(result.model_dump_json())


def recover(config: Path, scenario: Scenario) -> Trace:
    _team(config)
    config = workspace._local(config)
    storage = workspace._local(config.parent / ".nightshift")
    # Use the installed package, never modules or startup options from the workspace.
    environment = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL")
        if k in os.environ
    }
    with TemporaryDirectory(prefix="recovery-", dir=storage) as directory:

        def launch(stage: str, previous: bytes = b"") -> tuple[int, bytes]:
            command = [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "nightshift.recovery",
                stage,
                scenario,
                str(config),
                directory,
            ]
            with subprocess.Popen(
                command,
                env=environment,
                cwd=directory,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as child:
                try:
                    output, _ = child.communicate(previous, timeout=60)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                    raise Refused("Recovery worker exceeded its time limit.") from None
                if child.returncode != (_CRASH if stage == "interrupt" else 0):
                    raise Refused("Recovery worker failed.")
                return child.pid, output

        first, _ = launch("interrupt")
        _, payload = launch("resume")
        if scenario in ("rework", "scope-expansion", "budget-expansion"):
            _, payload = launch("pickup", payload)
        trace = _WorkerResult.model_validate_json(payload).trace
        return trace.model_copy(update={"workers": (first, *trace.workers)})


def describe(trace: Trace) -> str:
    interrupted = trace.interrupted
    parts = [
        f"# SIMULATED / {trace.run_id}",
        "Worker PIDs in order: " + " -> ".join(map(str, trace.workers)),
        f"Stopped after review of {interrupted.thread_id}.",
        f"Candidate events {interrupted.candidates} | Review {interrupted.reviews} "
        f"| QA {interrupted.qa}",
        f"Registry lookups {trace.lookups} | Simulated effects {trace.effects} "
        f"| Corrections {trace.corrections}",
        trace.reason,
    ]
    if trace.duplicate_refused:
        parts.append("Duplicate owner request rejected after worker restart.")
    if trace.report is not None:
        if trace.duplicate_refused:
            parts.extend(["", "**First window, before the owner returned A**"])
        parts.extend(["", markdown(trace.report)])
    if trace.next_report is not None:
        parts.extend(
            ["", "**Latest window, after the correction**", "", markdown(trace.next_report)]
        )
    return "\n".join(parts)


if __name__ == "__main__":
    try:
        _worker()
    except (OSError, ValueError, RuntimeError, workspace.SetupError, sqlite3.Error):
        sys.exit(1)
