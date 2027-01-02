# Replay GitHub notifications locally

The local verifier has no HTTP listener. It accepts a small subset of GitHub `issues` deliveries, checks the signature over the original request bytes, validates the configured installation and repository, and requests a fresh poll. A valid delivery has no authority to approve work, select a destination or start a worker.

After installation, run the signed synthetic examples from a checkout.

```sh
uv run --offline --locked pytest tests/test_webhook.py -q
```

The tests sign synthetic UTF-8 bytes with an inert test key. They replace the tracker's poll operation with a fixture to verify duplicate delivery, interrupted reads, unexpected payloads, a missed notification and polling fallback. No service credentials are required.

## Local queue contract

Create a `nightshift.webhook.WebhookQueue` with a dedicated local SQLite file in a trusted directory, a [GitHubTracker](github-intake.md) and a separate webhook secret of 32 to 4096 bytes. Keep any real secret in the trusted process. Never reuse an installation token as a webhook secret. Keep this database outside the checkout. Reopen it with the same installation, repository and team to resume.

- Call `receive(raw, delivery_id=identifier, event=event, signature=signature)` with original bytes, `X-GitHub-Delivery`, `X-GitHub-Event` and `X-Hub-Signature-256`. Bound input to 256 KiB. Only opened, edited, labeled, unlabeled, closed, reopened, deleted and transferred issues are supported. A valid new delivery returns true. An identical redelivery returns false. Invalid inputs and conflicting reuse of the same ID raise a fixed error.
- The queue stores digests of the delivery ID and content plus one pending flag. Delivery headers are outside the body signature. A different ID or out-of-order delivery can only request another read. Issue state, descriptions and dates come from the current tracker snapshot.
- Call `reconcile()` to coalesce pending hints into one poll. The operation serializes readers and writers for this small local demo. On failure it preserves the pending flag. A crash can repeat a read. No work is dispatched. A successful read replaces the prior snapshot. If there are no hints, the result is `None`.
- Use `reconcile(scheduled=True)` to also poll after missed events. The local demo retains at most 4096 delivery receipts. At capacity it rejects new hints, preserves duplicate detection and keeps scheduled reads available. Use ordinary polling if a queue is unavailable. The operator controls the interval.

See [GitHub delivery verification](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries). This example provides local reconciliation only. A network service would also need a bounded request reader, independent access control, rate limits and delivery retention management.
