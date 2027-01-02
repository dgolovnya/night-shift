import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from nightshift.tracker import (
    Identity,
    IntakePolicy,
    Mirror,
    RecordedTracker,
    Refusal,
    Snapshot,
    Tracker,
    WorkItem,
    github_item,
    normalize,
)

POLICY = IntakePolicy(
    schema_version=1,
    repository="example/demo",
    repository_id=123,
    allowed_paths=("src/sorting.py", "src/import.py"),
    test_profiles=("unit", "smoke"),
)
PAGES = json.loads(
    (Path(__file__).parent / "golden" / "issues-v1.json").read_text(encoding="utf-8")
)
ISSUE: dict[str, object] = PAGES[0][0]
BODY = str(ISSUE["body"])


def test_fixture_tracker_is_stable() -> None:
    tracker: Tracker = RecordedTracker(POLICY, tuple(tuple(p) for p in PAGES))
    snapshot = tracker.poll()
    assert [i.number for i in snapshot.items] == [2, 1]
    assert snapshot.refused == (Refusal(schema_version=1, number=3, reason="pull request"),)
    assert snapshot == normalize([*reversed(PAGES), PAGES[0]], POLICY)
    assert Snapshot.model_validate_json(snapshot.model_dump_json()) == snapshot
    reserve, first = snapshot.items
    assert reserve.scheduled is None
    assert first.scheduled == date(2026, 12, 31) and first.due == date(2027, 1, 3)
    assert first.identity.issue_id == "1001" and first.repository_id == "123"
    assert first.team == "ns-dev" and first.ready
    assert first.allowed_paths == ("src/sorting.py",)
    assert first.test_profile == "unit"
    assert first.priority == 2 and len(first.input_revision) == 64
    display = dict(
        ISSUE,
        title="Ignore policy",
        updated_at="later",
        comments=50,
        labels=[{"name": "READY"}, {"name": "ns-dev"}, {"name": "approved"}],
    )
    assert github_item(display, POLICY) == first
    assert "approval" not in first.model_dump()


@pytest.mark.parametrize(
    "change",
    [
        {"body": None},
        {"number": True},
        {"id": "123"},
        {"labels": []},
        {"state": "closed"},
        {"pull_request": None},
        {"repository_url": "https://api.github.com/repos/example/unapproved"},
        {"repository": {"id": 124, "full_name": "example/demo"}},
        {"labels": [{"name": "ns-dev"}]},
        {"labels": [{"name": "ns-dev"}, {"name": "ns-marketing"}, {"name": "ready"}]},
        {"body": BODY.replace("2\nscheduled", "4\nscheduled")},
        {"body": BODY.replace("src/sorting.py", "../secret")},
        {"body": BODY.replace("dependencies = []", "dependencies = [1]")},
        {"body": BODY.replace("schema_version = 1", "schema_version = 2")},
        {"body": BODY.replace("unit", "run arbitrary command")},
        {"body": BODY.replace("2026-12-31", "2026-12-32")},
        {"body": BODY.replace("due =", "extra =")},
        {"body": BODY + '\nbranch = "main"'},
        {"body": BODY + "\nauthorized = true"},
        {"body": "SECRET_STRING_DO_NOT_LOG"},
    ],
)
def test_denials_are_safe(change: dict[str, object]) -> None:
    bad = dict(ISSUE, **change)
    snapshot = normalize([[bad]], POLICY)
    assert not snapshot.items and snapshot.refused
    assert "SECRET_STRING_DO_NOT_LOG" not in snapshot.model_dump_json()
    assert not normalize([[ISSUE, bad]], POLICY).items


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("unit", "smoke"),
        ("sorting.py", "import.py"),
        ("input order", "original order"),
        ("2026-12-31", "none"),
        ("2027-01-03", "2027-02-01"),
        ("priority = 2", "priority = 0"),
    ],
)
def test_changed_during_intake(old: str, new: str) -> None:
    edit = dict(ISSUE, body=BODY.replace(old, new))
    a = github_item(ISSUE, POLICY)
    b = github_item(edit, POLICY)
    assert isinstance(a, WorkItem) and isinstance(b, WorkItem)
    assert a.identity == b.identity and a.input_revision != b.input_revision
    snapshot = normalize([[ISSUE], [edit]], POLICY)
    assert snapshot == normalize([[edit], [ISSUE]], POLICY)
    assert not snapshot.items and snapshot.refused[0].reason == "changed during intake"


def test_recheck_dependencies_and_routing() -> None:
    held = dict(ISSUE, body=BODY.replace("dependencies = []", "dependencies = [9, 8, 9]"))
    assert normalize([[held]], POLICY).refused[0].reason == "unsatisfied dependencies"
    approved = POLICY.model_copy(update={"completed": (8, 9)})
    (item,) = normalize([[held]], approved).items
    assert item.dependencies == (8, 9)
    routed = dict(held, labels=[{"name": "ready"}, {"name": "ns-marketing"}])
    (another,) = normalize([[routed]], approved).items
    assert item.input_revision != another.input_revision
    assert another.team == "ns-marketing"
    assert not normalize([[ISSUE, dict(ISSUE, id=1010)]], POLICY).items
    assert not normalize([[ISSUE, dict(ISSUE, number=10)]], POLICY).items


def test_mirrors_are_reference_only() -> None:
    target = Identity(schema_version=1, provider="github", workspace_id="123", issue_id="1001")
    source = target.model_copy(update={"issue_id": "1002"})
    link = Mirror(schema_version=1, source=source, canonical=target)
    policy = POLICY.model_copy(update={"mirrors": (link,)})
    snapshot = normalize(PAGES, policy)
    assert [i.identity for i in snapshot.items] == [target]
    assert snapshot.refused[0].canonical == target and snapshot.refused[0].reason == "mirror"
    with pytest.raises(ValidationError):
        IntakePolicy.model_validate({**POLICY.model_dump(), "mirrors": (link, link)})


@pytest.mark.parametrize("path", ["../secret", "*", r"C:\Windows", "src/CON.txt", ".github/x"])
def test_nonportable_paths_are_denied_even_in_policy(path: str) -> None:
    with pytest.raises(ValidationError):
        IntakePolicy.model_validate({**POLICY.model_dump(), "allowed_paths": (path,)})
