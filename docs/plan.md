# Preview a shift

Run these commands from an installed checkout. Each uses the same seven synthetic issues, two recorded pages and a fixed local shift start. No service, credentials or checkout changes are needed.

```sh
uv run --offline --locked nightshift plan
uv run --offline --locked nightshift plan --example-pins --mode strict
uv run --offline --locked nightshift plan --example-pins --mode continuous --format json
uv run --offline --locked nightshift plan --example-pins --preset autonomous-pr
```

The first command shows six unapproved nominations with their proposed scope and one blocked issue. The queue is empty. The explicit `--example-pins` option simulates the same owner choices in each run, with distinct pins bound to the selected mode and preset. The example uses its recorded clock for expiry.

| Issue | Decision | Strict Schedule | Continuous Work |
|---|---|---|---|
| 2 | Overdue and scheduled | First | First |
| 1 | Scheduled today | Second | Second |
| 3 | Unscheduled, explicitly opted into the reserve | Held | Third |
| 4 | Scheduled later | Future | Future |
| 5 | No owner pin | Unapproved | Unapproved |
| 6 | Pin expired | Expired | Expired |
| 7 | Depends on incomplete issue 99 | Blocked | Blocked |

The `queue` contains only issue numbers selected for this preview. Each item reports a reason, priority, scheduled date, proposed work date, due date, paths, criteria count, dependencies, checks, assigned branch and digests. The reserve, future and overdue lists describe dates and may overlap other decisions. An overdue issue can still require approval.

## Selection and scope

The operator supplies the shift start with an explicit UTC offset. Its local date stays fixed across midnight. A scheduled issue becomes eligible on that date or later, subject to readiness, dependencies, scope and a current pin. Scheduled work always comes first. Within each group, overdue work comes first, then lower numeric priority, earlier due date and smaller issue number. Only Continuous Work may include an unscheduled item with an explicit reserve opt-in. The task cap is 0 to 100. Excess eligible items are deferred. The preview does not enforce spending, model quota, retry or parallelism limits.

| Preset | Proposed delivery after independent review and QA |
|---|---|
| `supervised` | Owner confirms major steps and keeps a local patch |
| `autonomous` | Commit and push only to the assigned task branch |
| `autonomous-pr` | Also maintain a single draft pull request |

Every result is a dry run. The planner starts no workers, calls no models, runs no checks and cannot authorize Git, issue or deployment changes. The base is a configured ref such as `main`. No commit is assumed, even in an empty repository. A later execution service would have to resolve the actual base and verify its own authorizations.

## Read an approved sandbox

A trusted operator process can start `nightshift plan --github-stdin --format json` and supply one UTF-8 JSON object over a private stdin pipe. Keep the stream under 64 KiB. Supply the entire request from a trusted source, including the owner decisions. Do not copy any part of the grant into shell arguments, environment variables, files, issue fields or logs. Live mode rejects all example flags and interactive terminal input.

Use the [issue policy](issue-form.md) and a [single-repository read-only installation grant](github-intake.md). This sample shows the request shape with synthetic identifiers and placeholders. The issuer provides a fresh grant in memory.

```json
{
  "schema_version": 1,
  "policy": {
    "schema_version": 1,
    "repository": "example/demo",
    "repository_id": 123,
    "base_ref": "main",
    "allowed_paths": ["src/sorting.py"],
    "test_profiles": ["unit"],
    "completed": []
  },
  "team": "ns-dev",
  "shift_start": "2026-12-31T23:15:00-03:00",
  "task_cap": 1,
  "mode": "strict",
  "preset": "supervised",
  "pins": [],
  "grant": {
    "installation_id": 4,
    "repository_id": 123,
    "token": "<issued in memory>",
    "expires_at": "<issuer UTC timestamp>",
    "permissions": {"issues": "read", "metadata": "read"}
  }
}
```

1. Start with empty `pins`. Inspect the current issue separately. The preview omits the original text, credentials and response bodies. It contains repository details and approved path names, so keep private previews local.
2. After an independent owner decision, the trusted process can add an object to `pins` with that item's exact `number`, `input_revision` and `scope_digest`, an explicit `expires_at` timestamp with UTC offset, and `reserve` set to true only for an opted-in reserve task. Never automatically approve the first read. Each issue may have at most one pin.
3. Repeat with the same scope. The pin must be current both now and at shift start. A fresh read checks each selected issue before returning it. Invalid or unavailable input yields a fixed error. A successful preview may still have an empty queue.

The input revision binds the normalized [issue fields](issue-form.md). The scope digest additionally binds the installation, repository name and ID, base ref, deterministic `night-shift/issue-<number>` branch, checks, team, mode, preset, shift start and cap. A changed scope requires a new decision. Title, comments and display metadata cannot grant approval. A closed issue or a missing routing label prevents selection. The digests identify a decision's scope. The trusted process remains responsible for authenticating the owner and grant issuer.

## Integrate a local reader

Build `PlanSettings` from the trusted request without `grant`. Use `nightshift.planning.preview(source, settings)` with a recorded tracker or a configured GitHub tracker. With a [local webhook queue](webhook-replay.md) bound to that same GitHub tracker, call `preview(source, settings, queue=queue)`. It reconciles by polling even when an event was missed. The same selection rules apply. This optional integration acknowledges local hints in the external SQLite queue. The CLI itself uses polling only. The reported write count covers delivery and tracker changes.

Run `uv run --offline --locked pytest tests/test_planning.py -q` for the synthetic CLI, broker, event replay, stale issue, scope and scheduling checks.
