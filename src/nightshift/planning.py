"""Read-only planning from a current issue snapshot and isolated operator decisions."""

import json
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, model_validator

from nightshift.contracts import Contract, Identifier
from nightshift.github import Audit, GitHubTracker, InstallationBroker, IntakeError
from nightshift.tracker import IntakePolicy, Number, RecordedTracker, Refusal, Snapshot, WorkItem
from nightshift.webhook import WebhookQueue

type Mode = Literal["strict", "continuous"]
type Preset = Literal["supervised", "autonomous", "autonomous-pr"]
type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type Source = RecordedTracker | GitHubTracker
_DENIED = (
    "execution",
    "model_calls",
    "checkout_changes",
    "commit",
    "push",
    "open_pr",
    "merge",
    "tracker_writes",
    "deployment",
)
_DELIVERY = {
    "supervised": "Local patch after operator confirmation",
    "autonomous": "Commit and push to the task branch after checks",
    "autonomous-pr": "Commit, push and update one draft PR after checks",
}


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Pin(_Input):
    """Operator choice for a preview. This is never an execution grant."""

    number: Number
    input_revision: Digest
    scope_digest: Digest
    expires_at: AwareDatetime
    reserve: bool = False


class PlanSettings(Contract):
    policy: IntakePolicy
    team: Identifier
    shift_start: AwareDatetime
    task_cap: Annotated[int, Field(ge=0, le=100)]
    mode: Mode
    preset: Preset
    pins: tuple[Pin, ...] = ()

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.team not in self.policy.team_labels:
            raise ValueError("unmapped team")
        if len({pin.number for pin in self.pins}) != len(self.pins):
            raise ValueError("duplicate pin")
        return self


class _Grant(_Input):
    installation_id: Number
    repository_id: Number
    token: SecretStr
    expires_at: AwareDatetime
    permissions: dict[str, str]


class _Operator(PlanSettings):
    grant: _Grant


class Proposal(Contract):
    number: int
    priority: int
    scheduled: date | None
    due: date | None
    proposed: date | None
    input_revision: str
    scope_digest: str
    branch: str
    paths: tuple[str, ...]
    criteria_count: int
    dependencies: tuple[int, ...]
    required_checks: tuple[str, ...]
    status: str
    reason: str


class Plan(Contract):
    dry_run: Literal[True] = True
    source: Literal["github", "fixture"]
    repository: str
    repository_id: int
    team: str
    base_ref: str
    shift_start: AwareDatetime
    shift_date: date
    task_cap: int
    mode: Mode
    preset: Preset
    delivery_preview: str
    denied: tuple[str, ...] = _DENIED
    items: tuple[Proposal, ...]
    queue: tuple[int, ...]
    reserve: tuple[int, ...]
    future: tuple[int, ...]
    overdue: tuple[int, ...]
    unapproved: tuple[int, ...]
    expired: tuple[int, ...]
    deferred: tuple[int, ...]
    blocked: tuple[Refusal, ...]
    audit: Audit | None
    worker_starts: Literal[0] = 0
    model_calls: Literal[0] = 0
    writes: Literal[0] = 0


def _digest(
    item: WorkItem,
    settings: PlanSettings,
    installation: int | None,
    branch: str,
    checks: tuple[str, ...],
) -> str:
    fields = {
        "version": 1,
        "revision": item.input_revision,
        "installation": installation,
        "repository": settings.policy.repository,
        "repository_id": settings.policy.repository_id,
        "base_ref": settings.policy.base_ref,
        "branch": branch,
        "checks": checks,
        "team": settings.team,
        "mode": settings.mode,
        "preset": settings.preset,
        "shift_start": settings.shift_start.isoformat(),
        "task_cap": settings.task_cap,
    }
    return sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _describe(
    item: WorkItem,
    settings: PlanSettings,
    pin: Pin | None,
    installation: int | None,
    now: datetime,
) -> Proposal:
    branch = f"night-shift/issue-{item.number}"
    checks = (item.test_profile, "independent-review", "independent-qa")
    digest = _digest(item, settings, installation, branch, checks)
    day = settings.shift_start.date()
    status, reason = "unapproved", "Owner pin required"
    proposed = item.scheduled
    if pin:
        if pin.scope_digest != digest or pin.input_revision != item.input_revision:
            reason = "Revision or scope changed. New owner pin required"
        elif pin.expires_at <= max(now, settings.shift_start):
            status, reason = "expired", "Owner pin expired"
        elif item.scheduled is None:
            if settings.mode == "continuous" and pin.reserve:
                status, reason = "eligible", "Explicit reserve after scheduled work"
                proposed = day
            else:
                status, reason = "reserve", "Requires continuous mode and reserve opt-in"
        elif item.scheduled > day:
            status, reason = "future", "Scheduled for a later shift"
        else:
            status = "eligible"
            reason = (
                "Overdue scheduled work"
                if item.due and item.due < day
                else "Scheduled for this shift"
            )
            proposed = day
    return Proposal(
        schema_version=1,
        number=item.number,
        priority=item.priority,
        scheduled=item.scheduled,
        due=item.due,
        proposed=proposed,
        input_revision=item.input_revision,
        scope_digest=digest,
        branch=branch,
        paths=item.allowed_paths,
        criteria_count=len(item.criteria),
        dependencies=item.dependencies,
        required_checks=checks,
        status=status,
        reason=reason,
    )


def _rank(item: WorkItem, day: date) -> tuple[bool, bool, int, date, int]:
    return (
        item.scheduled is None,
        item.due is None or item.due >= day,
        item.priority,
        item.due or date.max,
        item.number,
    )


def preview(
    source: Source,
    settings: PlanSettings,
    *,
    queue: WebhookQueue | None = None,
) -> Plan:
    """Preview a fresh full snapshot. A consumed hint returns to ordinary polling."""
    if source.policy != settings.policy or (
        isinstance(source, GitHubTracker) and source.team != settings.team
    ):
        raise IntakeError("wrong_target")
    if queue is not None:
        if not isinstance(source, GitHubTracker) or not queue.belongs_to(source):
            raise IntakeError("wrong_queue")
        snapshot = queue.reconcile(scheduled=True)
        if snapshot is None:
            raise IntakeError("missing_snapshot")
    else:
        snapshot = source.poll()
    return _plan(source, settings, snapshot)


def _plan(source: Source, settings: PlanSettings, snapshot: Snapshot) -> Plan:
    day = settings.shift_start.date()
    pins = {pin.number: pin for pin in settings.pins}
    broker = source if isinstance(source, GitHubTracker) else None
    installation = broker.installation_id if broker else None
    selected: list[int] = []
    rows: list[Proposal] = []
    blocked = list(snapshot.refused)
    seen = {r.number for r in blocked}
    for item in sorted(snapshot.items, key=lambda i: _rank(i, day)):
        if item.team != settings.team:
            continue
        seen.add(item.number)
        pin = pins.get(item.number)
        now = datetime.now(UTC) if broker else settings.shift_start
        proposal = _describe(item, settings, pin, installation, now)
        if proposal.status == "eligible":
            if len(selected) >= settings.task_cap:
                proposal = proposal.model_copy(
                    update={"status": "deferred", "reason": "Shift task cap reached"}
                )
            else:
                if broker:
                    try:
                        broker.recheck(
                            item,
                            shift_date=day,
                            completed=settings.policy.completed,
                            reserve=item.scheduled is None,
                        )
                    except IntakeError as exc:
                        if str(exc) != "stale_nomination":
                            raise
                        blocked.append(
                            Refusal(
                                schema_version=1,
                                number=item.number,
                                reason="Issue changed or unavailable. Refresh and obtain a new pin",
                            )
                        )
                        continue
                selected.append(item.number)
        rows.append(proposal)
    for missing in sorted(set(pins).difference(seen)):
        blocked.append(
            Refusal(schema_version=1, number=missing, reason="Missing from current intake")
        )
    if broker:
        now = datetime.now(UTC)
        if any(pins[number].expires_at <= now for number in selected):
            raise IntakeError("pin_expired_during_read")

    def group(status: str) -> tuple[int, ...]:
        return tuple(i.number for i in rows if i.status == status)

    return Plan(
        schema_version=1,
        source="github" if broker else "fixture",
        repository=settings.policy.repository,
        repository_id=settings.policy.repository_id,
        team=settings.team,
        base_ref=settings.policy.base_ref,
        shift_start=settings.shift_start,
        shift_date=day,
        task_cap=settings.task_cap,
        mode=settings.mode,
        preset=settings.preset,
        delivery_preview=_DELIVERY[settings.preset],
        items=tuple(rows),
        queue=tuple(selected),
        blocked=tuple(blocked),
        reserve=tuple(i.number for i in rows if i.scheduled is None),
        overdue=tuple(i.number for i in rows if i.due and i.due < day),
        future=tuple(i.number for i in rows if i.scheduled and i.scheduled > day),
        unapproved=group("unapproved"),
        expired=group("expired"),
        deferred=group("deferred"),
        audit=broker.audit if broker else None,
    )


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate input")
    return data


def live_preview(data: bytes) -> Plan:
    """Parse a single trusted pipe input. Callers must never display validation details."""
    if len(data) > 65536:
        raise IntakeError("invalid_input")
    try:
        json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
        request = _Operator.model_validate_json(data)
        grant = request.grant
        settings = PlanSettings.model_validate_json(request.model_dump_json(exclude={"grant"}))
        broker = InstallationBroker(
            installation_id=grant.installation_id,
            repository_id=grant.repository_id,
            token=grant.token.get_secret_value(),
            expires_at=grant.expires_at,
            permissions=grant.permissions,
        )
        source = GitHubTracker(settings.policy, broker, team=settings.team)
        return preview(source, settings)
    except (ValueError, RuntimeError, RecursionError, OverflowError):
        pass
    raise IntakeError("invalid_or_unavailable_preview")


def example(
    *, mode: Mode = "strict", preset: Preset = "supervised", example_pins: bool = False
) -> Plan:
    """Built-in synthetic queue. Explicit example pins only apply to this fixture."""
    start = datetime.fromisoformat("2026-03-16T22:00:00+01:00")
    policy = IntakePolicy(
        schema_version=1,
        repository="example/demo",
        repository_id=123,
        allowed_paths=("src/sorting.py",),
        test_profiles=("unit",),
    )
    settings = PlanSettings(
        schema_version=1,
        policy=policy,
        team="ns-dev",
        shift_start=start,
        task_cap=3,
        mode=mode,
        preset=preset,
    )

    def issue(n: int, scheduled: str = "2026-03-16", due: str = "2026-03-20") -> dict[str, object]:
        return {
            "id": 1000 + n,
            "number": n,
            "repository_url": "https://api.github.com/repos/example/demo",
            "state": "open",
            "labels": [{"name": "ready"}, {"name": "ns-dev"}],
            "body": (
                '### Night Shift v1\n\nschema_version = 1\npaths = ["src/sorting.py"]\n'
                'criteria = ["Keep the input order for equal priorities."]\n'
                'test_profile = "unit"\n'
                f'priority = {n % 4}\nscheduled = "{scheduled}"\ndue = "{due}"\n'
                f"dependencies = {'[99]' if n == 7 else '[]'}"
            ),
        }

    source = RecordedTracker(
        policy,
        (
            (issue(1), issue(2, due="2026-03-15"), issue(3, scheduled="none")),
            (issue(4, scheduled="2026-03-19"), issue(5), issue(6), issue(7)),
        ),
    )
    if example_pins:
        proposals = preview(source, settings)
        pins = tuple(
            Pin(
                number=row.number,
                input_revision=row.input_revision,
                scope_digest=row.scope_digest,
                expires_at=start
                if row.number == 6
                else datetime.fromisoformat("2026-03-21T07:00:00+01:00"),
                reserve=row.number == 3,
            )
            for row in proposals.items
            if row.number != 5
        )
        settings = settings.model_copy(update={"pins": pins})
    return preview(source, settings)


def describe(plan: Plan) -> str:
    lines = [
        f"# Night Shift plan / {plan.source} / dry run only",
        f"Repository {plan.repository} ({plan.repository_id}) "
        f"/ base {plan.base_ref} / team {plan.team}",
        f"Shift {plan.shift_start.isoformat()} / {plan.mode} / task cap {plan.task_cap}",
        f"Preset {plan.preset} / {plan.delivery_preview} (preview only)",
        "Denied in this preview - " + ", ".join(plan.denied),
        "No model calls, worker starts or writes.",
    ]
    for name in ("queue", "overdue", "reserve", "future", "unapproved", "expired", "deferred"):
        values = getattr(plan, name)
        lines.append(f"- {name.title()} - " + (", ".join(map(str, values)) or "none"))
    for entry in plan.blocked:
        lines.append(f"- Blocked {entry.number or '?'} - {entry.reason}")
    for item in plan.items:
        lines.extend(
            [
                "",
                f"## Issue {item.number} / {item.status}",
                item.reason,
                f"- Priority {item.priority} / scheduled {item.scheduled or 'unset'}",
                f"- Proposed date {item.proposed or 'unset'} / due {item.due or 'unset'}",
                f"- Criteria {item.criteria_count} / dependencies "
                + (", ".join(map(str, item.dependencies)) or "none"),
                f"- Branch {item.branch} / paths " + ", ".join(item.paths),
                "- Checks " + ", ".join(item.required_checks),
                f"- Input revision {item.input_revision}",
                f"- Scope digest {item.scope_digest}",
            ]
        )
    return "\n".join(lines)
