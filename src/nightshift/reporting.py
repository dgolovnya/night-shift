"""Aggregate immutable demo events in a half-open virtual reporting window."""

from collections.abc import Iterable
from datetime import datetime
from typing import Literal

from pydantic import Field

from nightshift.contracts import Contract, Identifier
from nightshift.replay import START, STOP
from nightshift.scheduler import Attempt, Batch
from nightshift.workflow import Event


class Return(Contract):
    request_id: Identifier
    at: datetime
    task_id: Identifier
    candidate_id: Identifier
    actor: Literal["reviewer", "qa", "owner"]


class SharedCost(Contract):
    event_id: Identifier
    at: datetime
    usd_cents: int | None = Field(ge=0)


class Metrics(Contract):
    active_minutes: dict[str, int]
    duration_minutes: int
    returns: int
    technical_retries: int
    tokens: None = None
    cost_usd: str | None
    known_subtotal_usd: str


class Item(Contract):
    task_id: Identifier
    status: str
    candidate_id: str | None
    reason: str
    recovery: str
    next_action: str
    acceptance: str
    attempts: tuple[Identifier, ...]
    evidence: tuple[Event, ...]
    metrics: Metrics


class Report(Contract):
    run_id: Identifier
    source: Literal["simulated"] = "simulated"
    currency: Literal["USD"] = "USD"
    start: datetime
    end: datetime
    items: tuple[Item, ...]
    shared: tuple[SharedCost, ...]
    total: Metrics


def _unique[T](pairs: Iterable[tuple[str, T]]) -> tuple[T, ...]:
    seen: dict[str, T] = {}
    for key, event in pairs:
        if seen.setdefault(key, event) != event:
            raise ValueError("Conflicting duplicate event.")
    return tuple(seen.values())


def _metrics(
    attempts: tuple[Attempt, ...], returns: int, shared: tuple[SharedCost, ...] = ()
) -> Metrics:
    active = {
        agent: sum(getattr(a.effort, agent) for a in attempts)
        for agent in ("coordinator", "developer", "reviewer", "qa")
    }
    costs = [a.effort.usd_cents for a in attempts] + [e.usd_cents for e in shared]
    cents = sum(c for c in costs if c is not None)
    subtotal = f"{cents // 100}.{cents % 100:02d}"
    return Metrics(
        schema_version=1,
        active_minutes=active,
        duration_minutes=sum(active.values()),
        returns=returns,
        technical_retries=sum(a.technical_retry for a in attempts),
        cost_usd=None if None in costs else subtotal,
        known_subtotal_usd=subtotal,
    )


_CHECKS = {
    "11": "Confirm the order b, a, z and stable ties.",
    "12": "Confirm no row was imported and no patch was created.",
    "13": "Confirm count and total are zero and mean is null.",
}


def summarize(
    batch: Batch,
    run_id: str,
    *,
    start: datetime = START,
    end: datetime = STOP,
    returns: tuple[Return, ...] = (),
    shared: tuple[SharedCost, ...] = (),
) -> Report:
    """Count work by attempt start and returns by request time, including blocked jobs."""
    if start >= end:
        raise ValueError("Empty reporting window.")
    requests = _unique((r.request_id, r) for r in returns)
    charges = tuple(s for s in _unique((s.event_id, s) for s in shared) if start <= s.at < end)
    items: list[Item] = []
    ledger: list[Attempt] = []
    for result in _unique((r.task_id, r) for r in batch.results):
        attempts = tuple(
            a for a in _unique((a.event_id, a) for a in result.attempts) if start <= a.started < end
        )
        ledger.extend(attempts)
        count = sum(r.task_id == result.task_id and start <= r.at < end for r in requests)
        outcome = result.outcome
        check = _CHECKS[result.task_id]
        if result.status == "imported":
            check = "Confirm the simulated import of row 7 occurred once."
        if outcome and outcome.candidate and outcome.candidate.candidate_id == "B":
            check = "Confirm stable priority order and the all-tied order z, a."
        items.append(
            Item(
                schema_version=1,
                task_id=result.task_id,
                status=result.status,
                candidate_id=outcome.candidate.candidate_id
                if outcome and outcome.candidate
                else None,
                reason=result.reason,
                recovery=result.recovery,
                next_action=result.next_action,
                acceptance=check,
                attempts=tuple(a.event_id for a in attempts),
                evidence=outcome.events if outcome else (),
                metrics=_metrics(attempts, count),
            )
        )
    return Report(
        schema_version=1,
        run_id=run_id,
        start=start,
        end=end,
        items=tuple(items),
        shared=charges,
        total=_metrics(tuple(ledger), sum(i.metrics.returns for i in items), charges),
    )


def _row(label: str, metrics: Metrics) -> str:
    minutes = " | ".join(str(value) for value in metrics.active_minutes.values())
    cost = metrics.cost_usd or f"unknown ({metrics.known_subtotal_usd} known)"
    return (
        f"| {label} | {minutes} | {metrics.duration_minutes} | {metrics.returns} | "
        f"{metrics.technical_retries} | {cost} |"
    )


def markdown(report: Report) -> str:
    lines = [
        "# Night Shift morning report",
        "",
        f"**SIMULATED** / `{report.run_id}` / {report.start:%Y-%m-%d %H:%M} "
        f"to {report.end:%Y-%m-%d %H:%M} UTC",
        "",
        "Recorded role replies and simulated costs. Token usage is unknown.",
        "Active minutes exclude waiting. Only the owner can accept a candidate.",
        "",
        "| Task | Coordinator | Developer | Reviewer | QA | Minutes | Returns | Retries | USD |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    lines.extend(_row(item.task_id, item.metrics) for item in report.items)
    if report.shared:
        lines.append(_row("Shared", _metrics((), 0, report.shared)))
    lines.append(_row("Night", report.total))
    if report.total.cost_usd is None:
        lines.extend(
            ["", f"Incomplete total. Known subtotal USD {report.total.known_subtotal_usd}."]
        )
    for item in report.items:
        title = item.status.replace("_", " ").capitalize()
        candidate = f" (candidate {item.candidate_id})" if item.candidate_id else ""
        lines.extend(
            [
                "",
                f"## Task {item.task_id} | {title}{candidate}",
                "",
                item.reason,
                "- Recovered from the saved checkpoint."
                if item.recovery == "recovered" and item.task_id == "11"
                else f"- Recovery was {item.recovery.replace('_', ' ')}.",
                f"- {item.next_action}",
            ]
        )
        evidence = [ref for e in item.evidence for ref in e.evidence]
        if evidence:
            lines.append("- Evidence " + ", ".join(f"`{r}`" for r in evidence))
        lines.append(f"- [ ] {item.acceptance}")
    return "\n".join(lines)
