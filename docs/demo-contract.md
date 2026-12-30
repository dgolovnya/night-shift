# What the maintainer can verify

The [Night Shift core](https://github.com/dgolovnya/night-shift) is for a maintainer who wants to review a small batch after being away. **Product Manager recommendation** — let the maintainer inspect permissions before trusting automation. Start with a repeatable, offline setup. Later, demonstrate recovery and a rejected patch on synthetic data before authorizing a single live experiment.

The project manager owns the walkthrough. The platform developer owns the Python implementation. Separate reviewers and QA verify each change. Only the human owner can accept it.

## First checkpoint

Use CPython 3.12 in a clean virtual environment and an empty disposable workspace. After installation, disconnect the network. Inspect the proposed paths and permissions, generate a sample team, validate its four roles and run offline diagnostics. Compare an interactive setup with a scripted one. Try the same destination again and check that every original file is unchanged.

This checkpoint covers setup only. The [offline demo](../README.md#run-the-offline-morning-demo) implements the initial batch and morning report using sample identifiers independent of any tracker. The [recovery scenarios](../README.md#restart-and-rework-scenarios) exercise mid-task restart and automatic rework with synthetic decisions. Connected delivery remains future work.

## Replay specification

Use fixture revision `sample-v1`, one worker slot and a virtual clock. Admit the ordered batch [11, 12, 13] once at 22:00, with a 07:00 stop the following morning. Replay uses recorded role replies and simulated checks. Keep inputs, outputs and the event log separate from live results.

| Fixture and exact input | Expected observation | Proposed test |
|---|---|---|
| 11 · Sort by ascending priority only. Input `[("z",2),("b",1),("a",1)]`. The faulty secondary sort puts a before b. | IDs are `["b","a","z"]`. Stop after recording review of candidate A. Restart in a new process from that checkpoint. One review and one QA result reference A. The item awaits the owner. | `test_stable_sort_resumes_after_review` |
| 12 · Import `[{"id":7}]` with profile `missing` when only `local` is registered. | Check the approved profile registry once. Record the unresolved blocker and the next action. No import, retry or patch. Release the slot so 13 can start. | `test_missing_profile_releases_slot` |
| 13 · Summarize `[]` where the faulty implementation divides by zero. | Return `{"count":0,"total":0,"mean":null}`. Include the regression check and independent review and QA for C. Await the owner. | `test_empty_summary_after_blocker` |

### Try a safe remedy before skipping an item

For an item-specific obstacle, look for a remedy within the existing permissions, time and budget. Record the check, its outcome and any action needed from the owner. Never change the approved scope, substitute a different profile or acquire credentials to unblock work.

For issue 12, the workflow checks the approved local registry once and includes the result in the task data the coordinator can read. In the main replay only `local` exists. Tell the owner to supply or authorize the requested profile. Skip dependent work and pick the next eligible independent item. A restart or duplicate event must not repeat the check.

In a separate replay, the cached list is stale and the approved registry contains the exact requested profile. Refresh the lookup, verify the original authorization and proceed once with the simulated import (`test_exact_profile_recovered`). If authorization is revoked, the deadline or shared budget is exhausted, or a shared safety check fails, stop the queue. Never use item recovery to bypass a stop.

### Morning report at 07:00

**Simulated example.** The following values are fixed test inputs for Markdown and JSON. They represent no actual charges or measured agent performance. Times are active minutes per agent and exclude waiting for the owner, queue time and downtime.

| Issue | Outcome | Coordinator | Developer | Reviewer | QA | Returns for changes | Cost (USD) |
|---|---|---:|---:|---:|---:|---:|---:|
| 11 | Review A with the owner | 2 | 10 | 4 | 4 | 0 | 0.30 |
| 12 | Blocked after one lookup | 1 | 0 | 0 | 0 | 0 | 0.05 |
| 13 | Review C with the owner | 1 | 6 | 3 | 2 | 0 | 0.20 |
| Night | Two awaiting validation, one blocked | 4 | 16 | 7 | 6 | 0 | 0.55 |

Include all attempts for each issue, including diagnostics and rework. Add shared costs once on a separate line when present. There are none in this example. Show the currency and distinguish simulated, estimated and measured values. If a cost is unknown, mark the total incomplete and show only the known subtotal. For example, removing issue 12's cost leaves USD 0.50 known.

Count one return per distinct request to revise a candidate from review, QA or the owner, in the window when the request occurs. Track technical retries separately. Restarting or redelivering an event must leave counts, durations and costs unchanged. Compare both report formats against the table (`test_morning_report_totals`). After the owner returns A, expect one return for issue 11 in the new window, even if the request is delivered twice (`test_rework_counted_once`).

### Walk the queue with the owner

1. At 07:00, match the two pending candidates and one blocker against the table. Redeliver the initial event. The number of attempts stays unchanged (`test_duplicate_delivery`).
2. On issue 11, choose **Request changes** for A and ask for an all-tied case `[("z",1),("a",1)]` → `["z","a"]`. Keep A and its evidence on the same open issue. This owner decision authorizes the team to pick up the correction automatically in the next permitted work window. No second confirmation is needed within the original scope and remaining budget.
3. Deliver the same decision twice and restart the worker. Expect just one correction attempt for A. Ignore stale decisions and requests from agents. A pause, revocation or expired window prevents a start. The request cannot renew a window or raise a limit (`test_change_request_enqueues_once`).
4. Require independent review and QA on the revised candidate B. A's verdicts and the request to revise A cannot accept B. Return B to the owner for manual acceptance or another change request (`test_changed_candidate_needs_fresh_evidence`).
5. In separate variants, ask for a new export feature or simulate a correction that exceeds the remaining budget. Hold the affected task before extra work or spending. Show the owner the proposed scope or budget change and wait for explicit approval. Release the slot for other eligible work if shared limits permit (`test_rework_requires_approval_for_expansion`).
6. In a separate replay, revoke the batch while 12 holds the slot. Verify 13 never starts (`test_revoked_batch_stops_intake`). No agent closes an issue.

## Autonomy and Git delivery

These are planned presets. The current CLI creates a team and replays a simulated batch offline. Offline replay, read-only intake and the first isolated model trial keep Git delivery disabled, regardless of preset.

| Preset | Who starts the next step? | Delivery after independent review and QA |
|---|---|---|
| Supervised | The owner confirms each major stage | Keep a local patch by default |
| Autonomous | The team proceeds within approved limits | Automatically commit and push to the assigned task branch |
| Autonomous + PR | Same as Autonomous | Also open one draft pull request against the approved base and update it on rework |

During setup, show the owner the effective permissions and allow narrower settings. The owner chooses the repository, base, allowed task branch pattern and delivery mode once. Bind each admitted task to **one exact branch** from that policy. For example, issue 11 owns `night-shift/issue-11`. Issue 12 has no access to that branch. Neither issue text nor a model reply can select the destination.

Within the approved scope, the team can analyze code, edit the task copy, run allowed checks, address findings and continue to other eligible work. New dependencies, a broader scope or a larger budget require owner approval. No preset allows agents to change their own permissions, approve their own work, merge, close issues or deploy.

### Branch checks for the delivery service

1. Keep Git credentials outside the agents and task workspace. Only the trusted delivery service may write. Check the repository identity, allowed files, exact ref, operating window, budget and approval before each write. Check that the branch and pull request workflows cannot trigger unapproved actions.
2. Deliver only the frozen changes covered by passing independent review and QA. Create the assigned branch only if unused. Update only from its recorded head by fast-forward. Deny a different remote, another task's branch, default, shared or protected branches, tags, deletion, force pushes and changes to repository rules. If the branch moved unexpectedly, preserve the remote and report the conflict.
3. Give the owner the branch, exact commit ID and optional pull request link in the morning report. Keep the issue open for manual acceptance. After **Request changes**, verify B independently and append it to the same branch without another Git prompt. Keep A in history. If a delivery is interrupted, reconcile the remote head and pull request before retrying.

**Proposed test** — use a disposable local remote and a simulated pull request service. Deliver A for issue 11, repeat the event, then deliver B. Expect two commits in order, one task branch and one draft only in the PR preset. Confirm the base is unchanged. Simulate a competing commit, a different issue's destination and a missing QA result. Each must prevent delivery (`test_task_branch_delivery`).

## Separate live trial

Use **only** the sorting regression from 11. In an isolated disposable repository, pin the faulty revision and run the same assertion against it. Capture the initial failure, allow one bounded model-assisted patch, then run that assertion again. Record its result, the candidate identity, independent verdicts, elapsed time, usage and the human decision (`test_live_stable_sort`). A missing initial failure or missing permission stops the trial.

Before any live run the owner must select the sandbox and exact revision, allowed paths and checks, provider and model, credential scope and expiry, time window, spend limit and stop procedure. Until then live work is disabled. Use dedicated short-lived credentials supplied outside the repository. Never copy real tickets, customer data, private code, logs or credentials into fixtures or CI. Exclude publishing, deployment and production access.
