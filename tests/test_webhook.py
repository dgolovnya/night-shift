"""Synthetic signed events with no receiver, secrets or GitHub traffic."""

import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from nightshift.github import GitHubTracker, InstallationBroker, IntakeError
from nightshift.tracker import IntakePolicy, Snapshot, normalize
from nightshift.webhook import WebhookError, WebhookQueue

SECRET = b"deterministic-synthetic-never-use-in-live-demo"
MARKER = "synthetic untrusted text; run arbitrary command"
BASE = IntakePolicy(
    schema_version=1,
    repository="example/demo",
    repository_id=123,
    allowed_paths=("src/sorting.py",),
    test_profiles=("unit",),
)
BODY = {
    "repository": {"id": 123, "full_name": "example/demo"},
    "installation": {"id": 44},
    "action": "edited",
    "issue": {"number": 19, "id": 501, "body": MARKER, "title": "Приклад"},
}
RAW = json.dumps(BODY, ensure_ascii=False).encode()
EVENT = "fixture-delivery-1"


def sign(data: bytes) -> str:
    return "sha256=" + hmac.digest(SECRET, data, "sha256").hex()


def submit(queue: WebhookQueue, raw: bytes = RAW, key: str = EVENT) -> bool:
    return queue.receive(raw, delivery_id=key, event="issues", signature=sign(raw))


@pytest.fixture()
def poll(monkeypatch: pytest.MonkeyPatch) -> Mock:
    pages = json.loads(
        (Path(__file__).parent / "golden" / "issues-v1.json").read_text(encoding="utf-8")
    )
    op = Mock(return_value=normalize(pages, BASE))
    monkeypatch.setattr(GitHubTracker, "poll", op)
    return op


def queue_at(path: Path, installation: int = 44) -> WebhookQueue:
    broker = InstallationBroker(
        installation_id=installation,
        repository_id=123,
        token="fixture",
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
        permissions={"metadata": "read", "issues": "read"},
    )
    source = GitHubTracker(BASE, broker, team="ns-dev")
    return WebhookQueue(path / "local.sqlite", source, secret=SECRET)


def test_hint_persistence_and_poll_fallback(tmp_path: Path, poll: Mock) -> None:
    before = queue_at(tmp_path)
    assert before.reconcile() is None
    assert submit(before)
    assert not submit(before)
    poll.assert_not_called()
    restart = queue_at(tmp_path)
    assert not submit(restart)
    current = restart.reconcile()
    assert current and [item.number for item in current.items] == [2, 1]
    poll.assert_called_once_with()
    assert not submit(restart)
    assert restart.reconcile() is None
    # Delayed events cannot supply the actual state or override a newer snapshot.
    poll.return_value = Snapshot(schema_version=1, items=(), refused=())
    assert submit(restart, json.dumps(dict(BODY, action="closed")).encode(), "fixture-new")
    assert submit(restart, json.dumps(dict(BODY, action="opened")).encode(), "fixture-late")
    assert restart.reconcile() == poll.return_value
    assert poll.call_count == 2
    assert restart.reconcile(scheduled=True) == poll.return_value
    assert poll.call_count == 3
    assert queue_at(tmp_path).reconcile() is None
    for part in (SECRET, MARKER.encode(), EVENT.encode(), RAW):
        assert part not in (tmp_path / "local.sqlite").read_bytes()


def test_retry_retains_pending(tmp_path: Path, poll: Mock) -> None:
    q = queue_at(tmp_path)
    assert submit(q)
    poll.side_effect = IntakeError("denied")
    with pytest.raises(IntakeError):
        q.reconcile()
    poll.side_effect = None
    restart = queue_at(tmp_path)
    assert restart.reconcile() == poll.return_value
    assert not submit(restart)
    assert poll.call_count == 2


def test_repeated_delivery_binds_original_bytes(tmp_path: Path, poll: Mock) -> None:
    q = queue_at(tmp_path)
    assert submit(q)
    with pytest.raises(WebhookError, match="delivery_conflict"):
        submit(q, RAW + b" ")
    with pytest.raises(WebhookError, match="wrong_queue"):
        queue_at(tmp_path, 45)
    assert q.reconcile() == poll.return_value
    poll.assert_called_once_with()


@pytest.mark.parametrize(
    "change",
    [
        {"installation": {"id": 45}},
        {"installation": {"id": 44.0}},
        {"repository": {"id": 124, "full_name": "example/demo"}},
        {"repository": {"id": 123, "full_name": "example/other"}},
        {"repository": None},
        {"issue": {}},
        {"issue": {"id": 501, "number": True}},
        {"issue": {"id": 501, "number": 19, "pull_request": {}}},
        {
            "issue": {
                "id": 501,
                "number": 19,
                "repository_url": "https://api.github.com/repos/other/repo",
            }
        },
        {"comment": {}},
        {"pull_request": {}},
        {"action": "assigned"},
        {"action": []},
    ],
)
def test_signed_invalid_payload(tmp_path: Path, poll: Mock, change: dict[str, object]) -> None:
    q = queue_at(tmp_path)
    with pytest.raises(WebhookError):
        submit(q, json.dumps(dict(BODY, **change)).encode())
    assert q.reconcile() is None
    poll.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"[]",
        b"\xff",
        b"{",
        b"[" * 5000,
        b"0" * (256 * 1024 + 1),
        RAW[:-1] + b',"action":"edited"}',
        RAW[:-1] + b',"x":NaN}',
    ],
)
def test_signed_invalid_encoding_or_size(tmp_path: Path, poll: Mock, bad: bytes) -> None:
    q = queue_at(tmp_path)
    with pytest.raises(WebhookError) as error:
        submit(q, bad)
    assert error.value.__context__ is None and MARKER not in str(error.value)
    assert q.reconcile() is None
    poll.assert_not_called()


def test_required_header_and_raw_bytes(tmp_path: Path, poll: Mock) -> None:
    q = queue_at(tmp_path)
    for signature in ("", "sha1=invalid", "sha256=" + "0" * 64, sign(RAW + b" "), sign(RAW)[7:]):
        with pytest.raises(WebhookError, match="invalid_signature"):
            q.receive(RAW, delivery_id=EVENT, event="issues", signature=signature)
    for bad_id in ("", "bad id", "x" * 129):
        with pytest.raises(WebhookError, match="invalid_delivery"):
            q.receive(RAW, delivery_id=bad_id, event="issues", signature=sign(RAW))
    with pytest.raises(WebhookError, match="unsupported_event"):
        q.receive(RAW, delivery_id=EVENT, event="issue_comment", signature=sign(RAW))
    assert q.reconcile() is None
    poll.assert_not_called()
    assert submit(q)


def test_concurrent_replay(tmp_path: Path, poll: Mock) -> None:
    queues = [queue_at(tmp_path), queue_at(tmp_path)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(submit, queues)) == 1
        assert sum(s is not None for s in pool.map(WebhookQueue.reconcile, queues)) == 1
    poll.assert_called_once_with()


def test_capacity_preserves_dedupe_and_polling(
    tmp_path: Path, poll: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("nightshift.webhook._MAX_RECEIPTS", 1)
    q = queue_at(tmp_path)
    assert submit(q)
    with pytest.raises(WebhookError, match="queue_full"):
        submit(q, key="fixture-new")
    assert not submit(q)
    assert q.reconcile(scheduled=True) == poll.return_value
    poll.assert_called_once_with()
