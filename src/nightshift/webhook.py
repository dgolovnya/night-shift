"""Local GitHub notification hints. A delivery can only request a fresh read."""

import hmac
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

from nightshift import workspace
from nightshift.github import GitHubTracker
from nightshift.tracker import Snapshot

_MAX_PAYLOAD = 256 * 1024
_MAX_RECEIPTS = 4096
_ACTIONS = frozenset(
    {"opened", "edited", "labeled", "unlabeled", "closed", "reopened", "deleted", "transferred"}
)


class WebhookError(RuntimeError):
    """Fixed diagnostics without headers, repository data, credentials or issue text."""


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous JSON")
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("invalid JSON")


def _positive(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _validate(raw: bytes, source: GitHubTracker) -> None:
    payload = None
    try:
        payload = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError, OverflowError):
        pass
    if not isinstance(payload, dict):
        raise WebhookError("invalid_payload")
    installation = payload.get("installation")
    repo = payload.get("repository")
    issue = payload.get("issue")
    action = payload.get("action")
    if not isinstance(action, str) or action not in _ACTIONS:
        raise WebhookError("unsupported_action")
    if (
        not isinstance(installation, dict)
        or not _positive(installation.get("id"))
        or installation["id"] != source.installation_id
        or not isinstance(repo, dict)
        or not _positive(repo.get("id"))
        or repo["id"] != source.policy.repository_id
        or repo.get("full_name") != source.policy.repository
    ):
        raise WebhookError("wrong_target")
    if (
        not isinstance(issue, dict)
        or not _positive(issue.get("id"))
        or not _positive(issue.get("number"))
        or (
            "repository_url" in issue
            and issue["repository_url"]
            != f"https://api.github.com/repos/{source.policy.repository}"
        )
        or "pull_request" in issue
        or "pull_request" in payload
        or "comment" in payload
    ):
        raise WebhookError("invalid_issue")


class WebhookQueue:
    """One local queue per installation, repository and team. No public receiver."""

    def __init__(self, path: Path, source: GitHubTracker, *, secret: bytes) -> None:
        if type(secret) is not bytes or not 32 <= len(secret) <= 4096:
            raise WebhookError("invalid_secret")
        self.__secret = secret
        self._source = source
        self._path = workspace._local(path)
        self._scope = self._scope_id()
        with self._transaction(initial=True):
            pass

    def belongs_to(self, source: GitHubTracker) -> bool:
        return self._source is source and self._scope_id() == self._scope

    def _scope_id(self) -> str:
        target = (
            self._source.installation_id,
            self._source.policy.repository_id,
            self._source.policy.repository,
            self._source.team,
        )
        return sha256(json.dumps(target).encode()).hexdigest()

    @contextmanager
    def _transaction(self, *, initial: bool = False) -> Iterator[sqlite3.Connection]:
        if self._scope_id() != self._scope:
            raise WebhookError("wrong_queue")
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = workspace._local(self._path.with_name(self._path.name + suffix))
            if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
                raise WebhookError("invalid_storage")
        try:
            with closing(sqlite3.connect(self._path, isolation_level=None)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if (
                    initial
                    and version == 0
                    and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
                ):
                    db.execute(
                        "CREATE TABLE inbox(scope TEXT PRIMARY KEY, pending INTEGER NOT NULL)"
                    )
                    db.execute(
                        "CREATE TABLE receipts(delivery TEXT PRIMARY KEY, digest TEXT NOT NULL)"
                    )
                    db.execute("INSERT INTO inbox VALUES(?,0)", (self._scope,))
                    db.execute("PRAGMA user_version=1")
                elif (
                    version != 1
                    or db.execute(
                        "SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view')"
                    ).fetchone()
                ):
                    raise WebhookError("invalid_storage")
                if db.execute("SELECT scope FROM inbox LIMIT 2").fetchall() != [(self._scope,)]:
                    raise WebhookError("wrong_queue")
                yield db
                db.commit()
                return
        except sqlite3.Error:
            pass
        raise WebhookError("unavailable_storage")

    def receive(self, raw: bytes, *, delivery_id: str, event: str, signature: str) -> bool:
        """Authenticate original bytes before parsing. Never dispatch from the payload."""
        if type(raw) is not bytes or not 0 < len(raw) <= _MAX_PAYLOAD:
            raise WebhookError("invalid_size")
        if event != "issues":
            raise WebhookError("unsupported_event")
        if type(delivery_id) is not str or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", delivery_id):
            raise WebhookError("invalid_delivery")
        if (
            type(signature) is not str
            or not re.fullmatch(r"sha256=[0-9a-f]{64}", signature)
            or not hmac.compare_digest(
                signature[7:], hmac.digest(self.__secret, raw, "sha256").hex()
            )
        ):
            raise WebhookError("invalid_signature")
        _validate(raw, self._source)
        key = sha256(delivery_id.encode()).hexdigest()
        digest = sha256(raw).hexdigest()
        with self._transaction() as db:
            prior = db.execute("SELECT digest FROM receipts WHERE delivery=?", (key,)).fetchone()
            if prior:
                if prior != (digest,):
                    raise WebhookError("delivery_conflict")
                return False
            if db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] >= _MAX_RECEIPTS:
                raise WebhookError("queue_full")
            db.execute("INSERT INTO receipts VALUES(?,?)", (key, digest))
            db.execute("UPDATE inbox SET pending=1")
        return True

    def reconcile(self, *, scheduled: bool = False) -> Snapshot | None:
        """Coalesce hints into a single serialized poll. Failure preserves pending state."""
        with self._transaction() as db:
            pending = db.execute("SELECT pending FROM inbox").fetchone()
            if pending not in ((0,), (1,)):
                raise WebhookError("invalid_storage")
            if pending == (0,) and not scheduled:
                return None
            snapshot = self._source.poll()
            db.execute("UPDATE inbox SET pending=0")
            return snapshot
