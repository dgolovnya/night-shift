"""Versioned, provider-neutral work descriptions. A nomination never grants authority."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from pathlib import PureWindowsPath
from typing import Annotated, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from nightshift.contracts import Array, Contract, Identifier

type Number = Annotated[int, Field(gt=0, le=2**63 - 1)]
type Priority = Annotated[int, Field(ge=0, le=3)]
type PathName = Annotated[str, Field(min_length=1, max_length=240)]
type Criterion = Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")]


def _portable(path: str) -> bool:
    return all(
        re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._-]{0,95}", part)
        and not part.endswith(".")
        and not PureWindowsPath(part).is_reserved()
        for part in path.split("/")
    )


class Identity(Contract):
    provider: Identifier
    workspace_id: Identifier
    issue_id: Identifier


class Mirror(Contract):
    """External mapping. A mirror is a reference and cannot supply planning fields."""

    source: Identity
    canonical: Identity


class IntakePolicy(Contract):
    """Trusted configuration for one repository. Lists exact paths, never commands."""

    repository: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]+/[a-zA-Z0-9_-][a-zA-Z0-9._-]*$")]
    repository_id: Number
    base_ref: Identifier = "main"
    allowed_paths: Array[PathName]
    test_profiles: Array[Identifier]
    team_labels: Array[Identifier] = ("ns-dev", "ns-marketing")
    ready_label: Identifier = "ready"
    completed: tuple[Number, ...] = ()
    mirrors: tuple[Mirror, ...] = ()

    def canonical(self, source: Identity) -> Identity:
        return next((m.canonical for m in self.mirrors if m.source == source), source)

    @model_validator(mode="after")
    def safe_mapping(self) -> Self:
        labels = (*self.team_labels, self.ready_label)
        if any(label.lower() != label for label in labels) or len(set(labels)) != len(labels):
            raise ValueError("Use distinct lowercase routing labels.")
        if not all(map(_portable, self.allowed_paths)):
            raise ValueError("Use exact portable file paths.")
        aliases = {m.source for m in self.mirrors}
        if len(aliases) != len(self.mirrors) or any(m.canonical in aliases for m in self.mirrors):
            raise ValueError("Ambiguous mirror mapping.")
        return self


class WorkItem(Contract):
    """Untrusted descriptive data. Revision includes only normalized planning fields."""

    identity: Identity
    repository_id: Identifier
    number: Number
    base_ref: Identifier
    allowed_paths: Array[PathName]
    criteria: Array[Criterion]
    dependencies: tuple[Number, ...]
    test_profile: Identifier
    team: Identifier
    ready: bool
    priority: Priority
    scheduled: date | None
    due: date | None

    @property
    def input_revision(self) -> str:
        return sha256(self.model_dump_json().encode("utf-8")).hexdigest()


class Refusal(Contract):
    number: Number | None
    reason: str
    canonical: Identity | None = None


class Snapshot(Contract):
    items: tuple[WorkItem, ...]
    refused: tuple[Refusal, ...]


class Tracker(Protocol):
    def poll(self) -> Snapshot: ...


class _Label(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str


class _Issue(BaseModel):
    # Display metadata (including title, timestamps, comments and assignees) is inert.
    model_config = ConfigDict(strict=True)
    id: Number
    number: Number
    state: str
    repository_url: str
    labels: list[_Label]
    body: Annotated[str, Field(max_length=16384)]


class _Form(Contract):
    paths: Array[PathName]
    criteria: Array[Criterion]
    dependencies: list[Number]
    test_profile: Identifier
    priority: Priority
    scheduled: str
    due: str


def _day(value: str) -> date | None:
    if value == "none":
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Invalid date.")
    return date.fromisoformat(value)


def _form(source: str) -> _Form:
    heading, _, payload = source.strip().partition("\n")
    if heading.strip() != "### Night Shift v1":
        raise ValueError("Missing versioned issue form.")
    return _Form.from_toml(payload)


def github_item(raw: object, policy: IntakePolicy) -> WorkItem | Refusal:
    """Map one API issue or return a fixed diagnostic without copying private payloads."""
    if not isinstance(raw, dict):
        return Refusal(schema_version=1, number=None, reason="invalid issue")
    number = raw.get("number")
    safe_number = number if type(number) is int and 0 < number < 2**63 else None

    def reject(reason: str) -> Refusal:
        return Refusal(schema_version=1, number=safe_number, reason=reason)

    if "pull_request" in raw:
        return reject("pull request")
    try:
        issue = _Issue.model_validate(raw)
        if issue.repository_url != f"https://api.github.com/repos/{policy.repository}":
            return reject("unknown repository")
        if "repository" in raw:
            repository = raw["repository"]
            if (
                not isinstance(repository, dict)
                or type(repository.get("id")) is not int
                or repository["id"] != policy.repository_id
                or repository.get("full_name") != policy.repository
            ):
                return reject("unknown repository")
        repo = str(policy.repository_id)
        identity = Identity(
            schema_version=1, provider="github", workspace_id=repo, issue_id=str(issue.id)
        )
        canonical = policy.canonical(identity)
        if canonical != identity:
            return Refusal(
                schema_version=1, number=safe_number, reason="mirror", canonical=canonical
            )
        if issue.state != "open":
            return reject("closed or unknown state")
        labels = {label.name.lower() for label in issue.labels}
        teams = labels.intersection(policy.team_labels)
        if len(teams) != 1:
            return reject("missing or ambiguous team")
        form = _form(issue.body)
        if not set(form.paths).issubset(policy.allowed_paths):
            return reject("path outside policy")
        if form.test_profile not in policy.test_profiles:
            return reject("unknown test profile")
        if issue.number in form.dependencies:
            return reject("self dependency")
        if any(not criterion.isprintable() for criterion in form.criteria):
            return reject("invalid criterion")
        return WorkItem(
            schema_version=1,
            identity=identity,
            repository_id=repo,
            number=issue.number,
            base_ref=policy.base_ref,
            allowed_paths=tuple(sorted(set(form.paths))),
            criteria=tuple(form.criteria),
            dependencies=tuple(sorted(set(form.dependencies))),
            test_profile=form.test_profile,
            team=teams.pop(),
            ready=policy.ready_label in labels,
            priority=form.priority,
            scheduled=_day(form.scheduled),
            due=_day(form.due),
        )
    except (ValueError, RecursionError, OverflowError):
        return reject("missing or invalid issue fields")


def normalize(pages: Iterable[Iterable[object]], policy: IntakePolicy) -> Snapshot:
    """Fold overlapping pages. Never pick an arbitrary winner for conflicting revisions."""
    by_number: dict[int, WorkItem] = {}
    by_identity: dict[int, set[int | None]] = {}
    refused: set[Refusal] = set()
    for page in pages:
        for raw in page:
            if isinstance(raw, dict):
                key, number = raw.get("id"), raw.get("number")
                if type(key) is int and 0 < key < 2**63:
                    by_identity.setdefault(key, set()).add(
                        number if type(number) is int and 0 < number < 2**63 else None
                    )
            item = github_item(raw, policy)
            if isinstance(item, Refusal):
                refused.add(item)
                continue
            number = item.number
            first = by_number.setdefault(number, item)
            if first != item:
                refused.add(
                    Refusal(schema_version=1, number=number, reason="changed during intake")
                )
            if not item.ready:
                refused.add(Refusal(schema_version=1, number=number, reason="not ready"))
            if not set(item.dependencies).issubset(policy.completed):
                refused.add(
                    Refusal(schema_version=1, number=number, reason="unsatisfied dependencies")
                )
    for numbers in by_identity.values():
        if len(numbers) > 1:
            for conflict in numbers:
                refused.add(
                    Refusal(schema_version=1, number=conflict, reason="changed during intake")
                )
    blocked = {r.number for r in refused}
    items = sorted(
        (i for n, i in by_number.items() if n not in blocked), key=lambda i: (i.priority, i.number)
    )
    return Snapshot(
        schema_version=1,
        items=tuple(items),
        refused=tuple(
            sorted(refused, key=lambda r: (r.number or 0, r.reason, r.model_dump_json()))
        ),
    )


@dataclass(frozen=True)
class RecordedTracker:
    """Read synthetic issue pages without importing credentials or a network client."""

    policy: IntakePolicy
    pages: tuple[tuple[object, ...], ...]

    def poll(self) -> Snapshot:
        return normalize(self.pages, self.policy)
