# Read a single sandbox with a GitHub App

The Python adapter reads issue nominations for a single team. It runs in a trusted process. Keep that process and credentials separate from workers, models, untrusted checkouts, CI and issue text. Never send the raw response or token to the scheduler. Only a normalized snapshot and the numeric audit belong outside the process. The fixture tests use no credentials.

## Grant boundary

1. An operator selects one disposable private repository. Record its numeric ID and full name in protected configuration. Enable only read access to Issues and Metadata on a dedicated GitHub App restricted to that repository.
2. A trusted external issuer authenticates as that app and [mints an installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app). The issuer checks the installation ID against the operator's configuration, requests that exact repository ID and verifies the returned permissions and repository selection. Do not use a personal access token. Keep the signing key with the issuer. A token string alone does not establish its permissions.
3. Feed the token, its UTC expiry and the returned permission map directly into the broker using protected process input. Keep all secrets outside command arguments, configuration in the checkout, terminal output, logs, traces and agent sessions. Use a fresh grant after expiry. This adapter does not refresh, write or retry. A fresh one-hour grant may appear up to five seconds longer because the issuer and local clocks can differ slightly. The broker stops five seconds before the supplied expiry and checks again after each response. Greater skew requires clock correction.

The trusted process below receives the issuer's response in memory. All configuration including the shift's local start date, dependency evidence and team mapping comes from the operator. Supply a policy as described in the [issue form](issue-form.md).

```python
from datetime import datetime
from nightshift.github import GitHubTracker, InstallationBroker, IntakeError


def read_for_preview(policy, team, installation_id, response, shift_date, completed):
    broker = InstallationBroker(
        installation_id=installation_id,
        repository_id=policy.repository_id,
        token=response["token"],
        expires_at=datetime.fromisoformat(response["expires_at"]),
        permissions=response["permissions"],
    )
    source = GitHubTracker(policy, broker, team=team)
    snapshot = source.poll()
    if len(snapshot.items) != 1:
        raise IntakeError("expected_one_candidate")
    item = source.recheck(snapshot.items[0], shift_date=shift_date, completed=completed)
    return item, source.audit
```

At the process boundary, catch invalid input and transport failures without printing exceptions or tracebacks. Discard stale snapshots on denial. Use `source.audit.model_dump_json()` for redacted counters. The audit reports attempted grant checks and individual refreshes, page and row counts across polls, candidate and refusal counts from the last poll, the last status and zero writes.

## Reconciliation

Each poll and recheck verifies [installation repositories](https://docs.github.com/en/rest/apps/installations#list-repositories-accessible-to-the-app-installation) against both numeric ID and exact name. The adapter sends GET requests only to the fixed API host over HTTPS. It requests [open issues](https://docs.github.com/en/rest/issues/issues#list-repository-issues) filtered by team and readiness labels. It builds each page URL itself and follows no redirects. A response is limited to 4 MiB. The default poll limit is 20 pages of up to 100 records each. If more pages remain, the whole poll fails. A scheduled fresh poll replaces the previous snapshot, catching missed updates and label removal. All calls are explicit. There is no background daemon.

Before using a nomination, recheck the issue, label set, eligibility, current dependency evidence, revision and date. By default unscheduled items are held. Pass `reserve=True` only for an externally approved reserve item. The due date is part of the revision and informs priority. It cannot grant work. A successful read or recheck cannot start an agent, issue a grant or update the tracker. If access is revoked or the API denies or rate-limits the request, hold the plan until the next permitted reconciliation.
