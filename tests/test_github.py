"""Broker transport fixtures. No requests to the public API are made here."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from nightshift import github
from nightshift.github import GitHubTracker, InstallationBroker, IntakeError
from nightshift.tracker import IntakePolicy, WorkItem, normalize

NOW = datetime(2026, 12, 31, tzinfo=UTC)
DAY = NOW.date()
SECRET = "synthetic-credential-for-tests"
PERMISSIONS = {"metadata": "read", "issues": "read"}
BASE = IntakePolicy(
    schema_version=1,
    repository="example/demo",
    repository_id=123,
    allowed_paths=("src/sorting.py",),
    test_profiles=("unit",),
)
PAGE = json.loads((Path(__file__).parent / "golden" / "issues-v1.json").read_text(encoding="utf-8"))
ISSUE: dict[str, Any] = PAGE[0][0]
REPO = {"total_count": 1, "repositories": [{"id": 123, "full_name": "example/demo"}]}
TOKEN_ARGS: dict[str, Any] = dict(
    installation_id=1,
    repository_id=123,
    token=SECRET,
    expires_at=NOW + timedelta(minutes=30),
    permissions=PERMISSIONS,
)
ITEM = normalize([[ISSUE]], BASE).items[0]


class Response:
    def __init__(self, body: object, status: int = 200, **headers: str) -> None:
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status = status
        self.headers = headers

    def getheader(self, key: str) -> str | None:
        return self.headers.get(key)

    def read(self, limit: int) -> bytes:
        assert 0 < limit <= 4 * 1024 * 1024 + 1
        return self.body[:limit]


class Wire:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.script: list[Response] = []
        self.now = NOW
        self.delay = 0

    def __call__(self, host: str, timeout: int) -> "Wire":
        assert host == "api.github.com" and timeout == 15
        return self

    def request(self, method: str, url: str, *, headers: dict[str, str]) -> None:
        assert method == "GET"
        assert headers["Authorization"] == f"Bearer {SECRET}"
        assert headers["User-Agent"]
        assert SECRET not in url
        self.calls.append(url)

    def getresponse(self) -> Response:
        self.now += timedelta(minutes=self.delay)
        if not self.script:
            raise OSError(SECRET)
        return self.script.pop(0)

    def close(self) -> None:
        pass

    def tracker(self, policy: IntakePolicy = BASE, limit: int = 20) -> GitHubTracker:
        grant = InstallationBroker(**TOKEN_ARGS, clock=lambda: self.now)
        assert SECRET not in repr(grant)
        return GitHubTracker(policy, grant, team="ns-dev", max_pages=limit)


@pytest.fixture()
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    result = Wire()
    monkeypatch.setattr(github, "HTTPSConnection", result)
    return result


def test_pagination_missed_update_and_removal(wire: Wire) -> None:
    tracker = wire.tracker()
    rows = [dict(ISSUE, number=n, id=n + 1000) for n in range(1, 1001)]
    wire.script.append(Response(REPO))
    for start in range(0, 1000, 100):
        wire.script.append(
            Response(rows[start : start + 100], Link='<https://ignored.invalid/>; rel="next"')
        )
    wire.script.append(Response([rows[-1], dict(PAGE[1][1], id=2001, number=1001)]))
    first = tracker.poll()
    assert [i.number for i in first.items] == list(range(1, 1001))
    assert len(first.refused) == 1
    assert tracker.audit.rows == 1002 and tracker.audit.candidates == 1000
    assert wire.calls[0] == "/installation/repositories?per_page=2"
    for page, path in enumerate(wire.calls[1:], 1):
        assert urlsplit(path).path == "/repos/example/demo/issues"
        query = parse_qs(urlsplit(path).query)
        assert query["page"] == [str(page)] and query["per_page"] == ["100"]
        assert query["labels"] == ["ns-dev,ready"] and query["state"] == ["open"]
    edited = dict(ISSUE, body=ISSUE["body"].replace("unit", "smoke"))
    wire.script.extend([Response(REPO), Response([edited, rows[2]])])
    assert [i.number for i in tracker.poll().items] == [3]
    wire.script.extend([Response(REPO), Response([])])
    assert not tracker.poll().items
    assert tracker.audit.writes == 0 and tracker.audit.candidates == 0
    assert SECRET not in tracker.audit.model_dump_json()


def test_recheck_refreshes_grant_and_issue(wire: Wire) -> None:
    tracker = wire.tracker()
    wire.script.extend(
        [Response(REPO), Response([ISSUE]), Response(REPO), Response(dict(ISSUE, title="edited"))]
    )
    (prior,) = tracker.poll().items
    assert tracker.recheck(prior, shift_date=DAY) == prior
    assert wire.calls[2:] == [
        "/installation/repositories?per_page=2",
        "/repos/example/demo/issues/1",
    ]
    assert tracker.audit.grant_checks == 2 and tracker.audit.refreshes == 1
    wire.script.append(Response({}, 403))
    with pytest.raises(IntakeError, match="denied"):
        tracker.recheck(prior, shift_date=DAY)
    assert len(wire.calls) == 5


@pytest.mark.parametrize(
    "edits",
    [
        {"labels": []},
        {"labels": [{"name": "ready"}, {"name": "ns-marketing"}]},
        {"labels": [{"name": "ns-dev"}]},
        {"state": "closed"},
        {"id": 9999},
        {"number": 2},
        {"body": ISSUE["body"].replace("2027-01-03", "2027-05-01")},
        {"body": ISSUE["body"].replace("2026-12-31", "2026-12-30")},
        {"body": ISSUE["body"].replace("input order", "new order")},
        {"body": ISSUE["body"].replace("dependencies = []", "dependencies = [9]")},
        {"pull_request": {}},
    ],
)
def test_recheck_denies_changed_input(wire: Wire, edits: dict[str, object]) -> None:
    wire.script.extend([Response(REPO), Response(dict(ISSUE, **edits))])
    tracker = wire.tracker()
    with pytest.raises(IntakeError, match="stale_nomination"):
        tracker.recheck(ITEM, shift_date=DAY)
    assert tracker.audit.last_status == "stale_nomination"


def test_recheck_date_dependency_and_reserve(wire: Wire) -> None:
    policy = BASE.model_copy(update={"completed": (8,)})
    tracker = wire.tracker(policy)
    row = dict(ISSUE, body=ISSUE["body"].replace("dependencies = []", "dependencies = [8]"))
    task = normalize([[row]], policy).items[0]
    reserve = normalize(PAGE, policy).items[0]

    def fresh(
        data: object,
        item: WorkItem,
        *,
        evidence: tuple[int, ...] = (),
        day: date = DAY,
        allow: bool = False,
    ) -> WorkItem:
        wire.script.extend([Response(REPO), Response(data)])
        return tracker.recheck(item, shift_date=day, completed=evidence, reserve=allow)

    with pytest.raises(IntakeError, match="stale_nomination"):
        fresh(row, task)
    with pytest.raises(IntakeError, match="not_scheduled"):
        fresh(row, task, evidence=(8,), day=DAY - timedelta(days=1))
    assert fresh(row, task, evidence=(8,)) == task
    with pytest.raises(IntakeError, match="not_scheduled"):
        fresh(PAGE[1][0], reserve)
    assert fresh(PAGE[1][0], reserve, allow=True) == reserve


@pytest.mark.parametrize(
    "status,expected",
    [
        (301, "unexpected_response"),
        (401, "denied"),
        (403, "denied"),
        (404, "denied"),
        (429, "rate_limited"),
        (503, "unexpected_response"),
    ],
)
def test_http_denials(wire: Wire, status: int, expected: str) -> None:
    tracker = wire.tracker()
    wire.script.extend(
        [Response(REPO), Response(SECRET, status, Location="https://elsewhere.invalid")]
    )
    with pytest.raises(IntakeError, match=expected) as exc:
        tracker.poll()
    assert SECRET not in repr(exc.value) + tracker.audit.model_dump_json()
    assert len(wire.calls) == 2
    assert tracker.audit.candidates == 0 and tracker.audit.last_status == expected


@pytest.mark.parametrize(
    "grant",
    [
        {"token": ""},
        {"token": SECRET + "\n"},
        {"installation_id": False},
        {"permissions": {"issues": "write", "metadata": "read"}},
        {"permissions": {"issues": "read", "metadata": "read", "contents": "read"}},
        {"expires_at": NOW.replace(tzinfo=None)},
    ],
)
def test_missing_or_broad_grant(grant: dict[str, object]) -> None:
    with pytest.raises(IntakeError, match="invalid_grant"):
        InstallationBroker(**{**TOKEN_ARGS, **grant})


@pytest.mark.parametrize(
    "repo",
    [
        {},
        {"total_count": 2, "repositories": [REPO, REPO]},
        {"total_count": 1, "repositories": [{"id": 456, "full_name": "example/demo"}]},
        {"total_count": 1, "repositories": [{"id": 123, "full_name": "example/other"}]},
    ],
)
def test_wrong_installation(wire: Wire, repo: object) -> None:
    wire.script.append(Response(repo))
    with pytest.raises(IntakeError, match="wrong_repository"):
        wire.tracker().poll()
    assert len(wire.calls) == 1


def test_rotation_and_expiry(wire: Wire) -> None:
    tracker = wire.tracker()
    wire.script.extend([Response(REPO), Response([ISSUE])])
    wire.delay = 15
    with pytest.raises(IntakeError, match="expired"):
        tracker.poll()
    assert len(wire.calls) == 2
    with pytest.raises(IntakeError, match="expired"):
        tracker.recheck(ITEM)
    assert len(wire.calls) == 2


def test_bounded_pages_and_redacted_failures(wire: Wire) -> None:
    tracker = wire.tracker(limit=1)
    wire.script.extend(
        [Response(REPO), Response([ISSUE], Link='<https://ignored.invalid>; rel="next"')]
    )
    with pytest.raises(IntakeError, match="page_limit"):
        tracker.poll()
    wire.script.extend([Response(REPO), Response(b"x" * (4 * 1024 * 1024 + 1))])
    with pytest.raises(IntakeError, match="response_too_large"):
        tracker.poll()
    wire.script.extend([Response(REPO), Response({}, 403, **{"X-RateLimit-Remaining": "0"})])
    with pytest.raises(IntakeError, match="rate_limited"):
        tracker.poll()
    with pytest.raises(IntakeError, match="unavailable") as exc:
        tracker.poll()
    assert exc.value.__context__ is None and SECRET not in str(exc.value)
    assert tracker.audit.writes == 0


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (3600.272749, "ready"),
        (3605, "ready"),
        (3605.000001, "invalid_grant"),
        (5, "expired"),
        (0, "expired"),
        (-1, "expired"),
    ],
)
def test_maximum_clock_skew(wire: Wire, seconds: float, expected: str) -> None:
    grant = InstallationBroker(
        **{**TOKEN_ARGS, "expires_at": NOW + timedelta(seconds=seconds)}, clock=lambda: wire.now
    )
    source = GitHubTracker(BASE, grant, team="ns-dev")
    if expected == "ready":
        wire.script.extend([Response(REPO), Response([ISSUE])])
        assert source.poll().items == (ITEM,)
    else:
        with pytest.raises(IntakeError, match=expected):
            source.poll()
        assert wire.calls == []
