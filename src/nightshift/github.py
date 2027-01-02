"""Read-only GitHub issue intake using a trusted, short-lived installation grant."""

import json
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPSConnection
from urllib.parse import urlencode

from nightshift.contracts import Contract
from nightshift.tracker import IntakePolicy, Refusal, Snapshot, WorkItem, normalize

_LIMIT = 4 * 1024 * 1024
_CLOCK_MARGIN = timedelta(seconds=5)
_PERMISSIONS = {"issues": "read", "metadata": "read"}


class IntakeError(RuntimeError):
    """Fixed error codes, without payloads, response details or credentials."""


def _utc() -> datetime:
    return datetime.now(UTC)


class InstallationBroker:
    """The trusted issuer supplies metadata from one installation-token response.

    The broker owns the credential. The caller cannot select a host or send arbitrary
    HTTP operations. Never follow redirects, forward a token or retry on denial.
    """

    def __init__(
        self,
        *,
        installation_id: int,
        repository_id: int,
        token: str,
        expires_at: datetime,
        permissions: Mapping[str, str],
        clock: Callable[[], datetime] = _utc,
    ) -> None:
        if (
            type(installation_id) is not int
            or installation_id <= 0
            or type(repository_id) is not int
            or repository_id <= 0
            or not isinstance(token, str)
            or not token
            or not token.isascii()
            or not token.isprintable()
            or " " in token
            or not isinstance(expires_at, datetime)
            or expires_at.utcoffset() != timedelta()
            or permissions != _PERMISSIONS
        ):
            raise IntakeError("invalid_grant")
        self.installation_id = installation_id
        self._repository_id = repository_id
        self._expires_at = expires_at
        self._clock = clock
        self.__token = token

    def _guard(self, policy: IntakePolicy) -> None:
        if policy.repository_id != self._repository_id:
            raise IntakeError("wrong_repository")
        remaining = self._expires_at - self._clock()
        # A fresh grant can appear slightly longer than one hour on a slow client.
        # Stop early by the same margin. Never extend the actual expiry.
        if remaining <= _CLOCK_MARGIN:
            raise IntakeError("expired")
        if remaining > timedelta(hours=1) + _CLOCK_MARGIN:
            raise IntakeError("invalid_grant")

    def _get(self, policy: IntakePolicy, path: str) -> tuple[object, bool]:
        self._guard(policy)
        try:
            connection = HTTPSConnection("api.github.com", timeout=15)
            try:
                connection.request(
                    "GET",
                    path,
                    headers={
                        "User-Agent": "Night-Shift-Read-Only",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2026-03-10",
                        "Authorization": f"Bearer {self.__token}",
                    },
                )
                response = connection.getresponse()
                if response.status == 429 or (
                    response.status == 403
                    and (
                        response.getheader("X-RateLimit-Remaining") == "0"
                        or response.getheader("Retry-After") is not None
                    )
                ):
                    raise IntakeError("rate_limited")
                if response.status in (401, 403, 404):
                    raise IntakeError("denied")
                if response.status != 200:
                    raise IntakeError("unexpected_response")
                data = response.read(_LIMIT + 1)
                if len(data) > _LIMIT:
                    raise IntakeError("response_too_large")
                more = 'rel="next"' in (response.getheader("Link") or "")
                body = json.loads(data.decode("utf-8"))
            finally:
                connection.close()
        except IntakeError:
            raise
        except Exception:
            # Even an HTTP parser exception can contain private headers or issue text.
            pass
        else:
            self._guard(policy)
            return body, more
        raise IntakeError("unavailable")

    def _verify(self, policy: IntakePolicy) -> None:
        body, more = self._get(policy, "/installation/repositories?per_page=2")
        if (
            not isinstance(body, dict)
            or more
            or type(body.get("total_count")) is not int
            or body["total_count"] != 1
        ):
            raise IntakeError("wrong_repository")
        repos = body.get("repositories")
        if not isinstance(repos, list) or len(repos) != 1:
            raise IntakeError("wrong_repository")
        repo = repos[0]
        if (
            not isinstance(repo, dict)
            or type(repo.get("id")) is not int
            or repo["id"] != self._repository_id
            or repo.get("full_name") != policy.repository
        ):
            raise IntakeError("wrong_repository")


class Audit(Contract):
    grant_checks: int = 0
    pages: int = 0
    rows: int = 0
    refreshes: int = 0
    candidates: int = 0
    refusals: int = 0
    writes: int = 0
    last_status: str = "idle"


class GitHubTracker:
    """Fresh, bounded snapshots. Only return normalized candidates to the caller."""

    def __init__(
        self, policy: IntakePolicy, broker: InstallationBroker, *, team: str, max_pages: int = 20
    ) -> None:
        if not isinstance(broker, InstallationBroker):
            raise IntakeError("missing_grant")
        if (
            team not in policy.team_labels
            or type(max_pages) is not int
            or not 1 <= max_pages <= 100
        ):
            raise IntakeError("invalid_filter")
        self.policy = policy
        self._broker = broker
        self.team = team
        self._max_pages = max_pages
        self._audit = Audit(schema_version=1)

    @property
    def installation_id(self) -> int:
        return self._broker.installation_id

    @property
    def audit(self) -> Audit:
        return self._audit

    def _begin(self) -> None:
        self._audit = self.audit.model_copy(
            update={"grant_checks": self.audit.grant_checks + 1, "last_status": "checking"}
        )
        self._broker._verify(self.policy)

    def _pages(self) -> Iterator[list[object]]:
        for page in range(1, self._max_pages + 1):
            query = urlencode(
                {
                    "state": "open",
                    "labels": f"{self.team},{self.policy.ready_label}",
                    "sort": "created",
                    "direction": "asc",
                    "per_page": 100,
                    "page": page,
                }
            )
            payload, more = self._broker._get(
                self.policy, f"/repos/{self.policy.repository}/issues?{query}"
            )
            if not isinstance(payload, list) or len(payload) > 100:
                raise IntakeError("invalid_page")
            self._audit = self.audit.model_copy(
                update={"pages": self.audit.pages + 1, "rows": self.audit.rows + len(payload)}
            )
            yield payload
            if not more:
                break
        else:
            raise IntakeError("page_limit")

    def poll(self) -> Snapshot:
        """Reconcile the current open set on every tick, including label removal."""
        try:
            self._begin()
            snapshot = normalize(self._pages(), self.policy)
            items = tuple(i for i in snapshot.items if i.team == self.team)
            refused = snapshot.refused + tuple(
                Refusal(schema_version=1, number=i.number, reason="other team")
                for i in snapshot.items
                if i.team != self.team
            )
            self._broker._guard(self.policy)
            self._audit = self.audit.model_copy(
                update={"last_status": "ready", "candidates": len(items), "refusals": len(refused)}
            )
            return Snapshot(schema_version=1, items=items, refused=refused)
        except IntakeError as error:
            self._audit = self.audit.model_copy(
                update={"last_status": str(error), "candidates": 0, "refusals": 0}
            )
            raise

    def recheck(
        self,
        item: WorkItem,
        *,
        shift_date: date | None = None,
        completed: tuple[int, ...] = (),
        reserve: bool = False,
    ) -> WorkItem:
        """Re-read an earlier nomination using fresh trusted dependency evidence.

        Success confirms a revision only. Approval, expiry and budget checks remain
        separate. A due date is a priority input and never a grant extension.
        """
        try:
            if shift_date is not None and type(shift_date) is not date:
                raise IntakeError("invalid_shift_date")
            if (
                item.team != self.team
                or item.repository_id != str(self.policy.repository_id)
                or item.identity.workspace_id != item.repository_id
                or item.identity.provider != "github"
                or type(item.number) is not int
                or item.number <= 0
            ):
                raise IntakeError("wrong_target")
            self._begin()
            self._audit = self.audit.model_copy(update={"refreshes": self.audit.refreshes + 1})
            raw, _ = self._broker._get(
                self.policy, f"/repos/{self.policy.repository}/issues/{item.number}"
            )
            if any(type(n) is not int or n <= 0 for n in completed):
                raise IntakeError("invalid_dependencies")
            current = normalize([[raw]], self.policy.model_copy(update={"completed": completed}))
            if not current.items or current.items[0].input_revision != item.input_revision:
                raise IntakeError("stale_nomination")
            fresh = current.items[0]
            day = shift_date or _utc().date()
            if (fresh.scheduled is None and reserve is not True) or (
                fresh.scheduled is not None and fresh.scheduled > day
            ):
                raise IntakeError("not_scheduled")
            self._broker._guard(self.policy)
            self._audit = self.audit.model_copy(update={"last_status": "ready"})
            return fresh
        except IntakeError as error:
            self._audit = self.audit.model_copy(update={"last_status": str(error)})
            raise
