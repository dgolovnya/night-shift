# Night Shift

**A self-hosted workflow for getting reviewed software changes ready while the team is offline.**

Start with the [demo contract](docs/demo-contract.md) for the sample inputs, expected evidence and decisions reserved for the maintainer. The workflow below describes the target design. No live run or measured savings are claimed.

## Run the CLI from a checkout

Use [uv](https://docs.astral.sh/uv/) 0.12.0 from the repository root. The first sync provisions CPython 3.12.13 and the locked dependencies. No service accounts or API keys are needed.

```sh
uv sync --locked
uv run --locked nightshift --help
uv run --locked nightshift --version
```

### Set up an offline team

After sync, the following commands work without a network connection. The preview lists every destination and each role's capabilities.

```sh
uv run --offline --locked nightshift init --template sample --output ./sample-team --dry-run
uv run --offline --locked nightshift init --template sample --output ./sample-team
uv run --offline --locked nightshift validate --config ./sample-team/team.toml
uv run --offline --locked nightshift doctor --offline --config ./sample-team/team.toml
```

For the interactive equivalent run `uv run --offline --locked nightshift init`, accept the default folder, decline the optional writer and confirm the preview. To include a fifth role, select the writer in the wizard or append `--writer` to the scripted init commands. Choose a fresh directory name for each run. Setup accepts one portable folder name under the current directory and refuses existing paths, nested paths and links. Work in a local directory you control.

Open `team.toml` for the role definitions and `policy.toml` for the offline restrictions. Each agent has rules and a result schema, and each skill has a procedure. Run `uv run --offline --locked python -m unittest discover -s sample-team/tests` to compare the generated files with the contracts.

`validate` checks the team and its adjacent policy. `doctor --offline` additionally checks installed versions, role and skill files, then writes and reads a temporary probe in the ignored `.nightshift/` folder. These commands do not execute any team code.

### Run the offline morning demo

Use the team generated above. A single worker routes recorded replies through a local LangGraph workflow and runs the two bundled regression examples. The sample uses a virtual clock, simulated USD costs and synthetic approvals. It requires no API key or service.

```sh
uv run --offline --locked nightshift demo --config sample-team/team.toml
uv run --offline --locked nightshift report --config sample-team/team.toml --format json
```

Look for candidates A and C awaiting your decision, with task 12 blocked after one registry lookup. Compare the [expected Markdown](tests/golden/sample-v1.md) and [JSON](tests/golden/sample-v1.json). Both commands default to Markdown and accept `--format json`. Add `--missing-cost` to **both** commands to see the known USD 0.50 subtotal when one cost is unavailable. The scheduler still reserves the five simulated cents for task 12.

The first demo saves a typed event log under `sample-team/.nightshift/` as `sample-v1.json` or `sample-v1-missing-cost.json`. A repeat invocation or a new process reads the existing completed log without running the tasks again. Each variant accepts only the expected byte fingerprint of its fixed UTF-8 sample. Edited logs are refused and preserved. Generate another team in a fresh directory to start over.

The demo uses packaged examples. The empty fixture files are placeholders. Try the [restart and rework scenarios](#restart-and-rework-scenarios) to interrupt actual local processes. Tracker access, live models and server operations remain future work.

### Contributor checks

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy
uv run --locked pytest
uv build --wheel
```

The [checks workflow](.github/workflows/checks.yml) installs the wheel from `dist/` in a second environment and runs it outside the checkout. To verify the test runner itself, place `def test_control(): assert False` in a disposable `test_control.py` outside the repository. Run `uv run --locked pytest path/to/test_control.py` from the checkout. Expect one failing assertion and exit code 1.

## What should be on my desk in the morning?

At 22:00 a maintainer approves three small issues against known revisions. At 07:00 they get two reviewable patches with tests, a short explanation for one blocked issue and a checklist for each decision. Closing an issue remains a human action. Shutting down the maintainer’s laptop has no effect on a run hosted on a separate machine.

The interesting engineering problem is what happens at 02:13 when the worker restarts after recording a review. The system should recover the same candidate, verify its evidence and continue with QA exactly once for that attempt. Anyone should be able to reproduce this behavior offline.

## The first demo

Use three independent fixtures in a tiny sample project. Pin the task input, source revision, role outputs, event sequence and expected report. Use a virtual clock for the example times. Label simulated output clearly in both the CLI and the report.

| Issue | Input | Expected evidence |
|---|---|---|
| #11 | Sorting a small list loses the original order of ties | Candidate A, review A, QA A, awaiting human validation |
| #12 | Import requested against an unavailable test profile | Check the approved profile registry once. If unresolved, record the blocker, skip the import and free the slot for #13 |
| #13 | Empty input produces an incorrect summary | Candidate C with a regression case, review C and QA C, awaiting human validation |

The [sample morning report](docs/demo-contract.md#morning-report-at-0700) shows the cost of each issue, active time per agent, returns for changes and the overnight total. The [recovery example](docs/demo-contract.md#try-a-safe-remedy-before-skipping-an-item) shows when the team can proceed on its own and when it must stop.

Use the [demo and report commands](#run-the-offline-morning-demo) to reproduce the batch. A separate test revokes the batch mid-run and verifies that #13 never starts.

### Restart and rework scenarios

After [team setup](#set-up-an-offline-team), run the installed CLI in the same directory. From a checkout, prefix each command with `uv run --offline --locked`.

```sh
nightshift demo --config sample-team/team.toml --scenario restart-after-review
nightshift demo --config sample-team/team.toml --scenario rework --format json > rework.json
```

The first worker exits abruptly after saving the review in SQLite. A new process reclaims the original attempt, checks its evidence and runs QA. The CLI reports process IDs, a trace for the interrupted attempt, registry lookups, receipts at a local fake destination and the simulated morning report. The temporary databases live inside the workspace's ignored `.nightshift/` directory during each invocation. Save the output to retain the trace. The separate `report` command reads only the basic sample.

| `--scenario` | What to check |
|---|---|
| `restart-after-review` | One candidate, review and QA for task 11. One unsuccessful profile lookup for task 12. Task 13 proceeds. |
| `revoked` | The fixture owner revokes the batch during task 12. Task 13 never starts. |
| `expired-window` | The original deadline expires after review. No QA, later work or completed report. |
| `rework` | A third process receives a duplicate change request. It starts exactly one correction in the next window. B has fresh review and QA for the all-tied regression and awaits the owner. |
| `scope-expansion` | Export requires owner approval. No correction starts. |
| `budget-expansion` | The fixture allows 29 cents for a 30-cent correction. No correction starts. |

These are synthetic actions with a virtual clock. In `rework`, the first report captures the original batch before the owner returned A. The next report counts that request once at 07:00 and includes the correction from the next permitted 22:00 start. No issue is closed.

## Architecture

```mermaid
flowchart LR
    A["Fixture or issue tracker"] --> B["Normalize and reconcile"]
    B --> C["Policy checks and approved queue"]
    H["Human confirmation"] --> C
    C --> D["LangGraph state machine"]
    D --> E["Isolated role runner"]
    E --> F["Verified artifacts and results"]
    F --> D
    D --> G["Checkpoint and event log"]
    G --> I["Morning report"]
    I --> H
```

| Component | Proposed implementation | Responsibility |
|---|---|---|
| Core | Python 3.12, Pydantic, TOML | Validate task, agent, capability, policy, evidence and decision schemas. Use stable IDs and version every contract |
| Workflow | [LangGraph StateGraph](https://docs.langchain.com/oss/python/langgraph/overview) | Represent decision points, review, QA, blocked paths, human validation and resumable loops. Keep branching rules testable without an LLM |
| Agent adapter | Replay first, then one explicitly configured model adapter | Start each specialist with its own context, skills, capabilities and typed reply. [LangChain](https://docs.langchain.com/oss/python/langchain/overview) is optional for model/tool integrations |
| State | [SQLite checkpointer for development, PostgreSQL for a server installation](https://docs.langchain.com/oss/python/langgraph/persistence) | Persist graph progress. Keep a separate application ledger for approvals, job leases, effects and audit events |
| Entry points | Typer CLI, later a FastAPI service and independent scheduler process | Separate configuration, read-only status, admission, pause and event intake. Start with one worker |
| Operations | Docker Compose for the demo, pytest, Ruff, mypy, GitHub Actions | Provide a reproducible local environment, automated contract checks and a clean CI run. Use a stronger isolation boundary for untrusted jobs |
| Diagnostics | Structured logs, optional OpenTelemetry | Record stage latency, resource use, failure categories and trace IDs. Disable external trace export by default |

**Why a graph?** A plain Python scheduler is enough to wake up at night. State becomes useful when an independent reviewer rejects a patch, an operator interrupts a batch, or QA must resume on the exact artifact after a restart. LangGraph manages these transitions. The scheduler decides when a task is eligible. A separate policy service authorizes every effect.

### One role per agent

The [sample team](src/nightshift/sample/team.toml) ships in the wheel. Inspect the [version 1 contracts](src/nightshift/contracts.py) with `uv run --locked python` and the following example.

```python
from nightshift.contracts import Team, sample_config

team = Team.from_toml(sample_config(writer=True))
for agent in team.agents:
    print(agent.id, agent.on, agent.capabilities, agent.output)
```

The optional [writer](src/nightshift/sample/writer.toml) can produce a draft from supplied fixtures. Each registered handler has an exact set of versioned skills, permissions and a typed output. An unknown field, additional permission or role mismatch fails validation. Instructions are inert text. `Team.assign` checks availability and `Team.check_handoff` checks the assigned role against the result. A review or QA verdict must reference the supplied candidate, task and base revision. Only a fixture owner can declare approval. These schema checks perform no execution, authentication or persistence.

The sample has a coordinator, developer, reviewer and QA specialist. Removing a role removes its authority. A missing reviewer cannot be replaced by the developer. The owner is a human identity. The scheduler, policy checks, credential store and report renderer are conventional services.

The installer should generate one folder per selected agent. Each folder contains instructions, a versioned skill list, a response schema and test cases. The registry maps `on` to a trusted internal event, `skills` to reviewed procedures and `capabilities` to operations the broker may grant. Only registered handlers can execute. A TOML entry cannot import arbitrary Python, pass shell commands or grant itself access.

A new specialist should be addable without rewriting the core. Register an event, a typed result and a reviewed capability subset. Add a passing fixture and at least one denial test. A non-code role such as a documentation writer can produce a draft from accepted evidence without access to the repository or publishing account.

### Target layout for durable replay

```text
sample-team/
  team.toml                   # selected profiles, entry points and modes
  policy.toml                 # limits, allowed repositories and actions
  agents/
    coordinator/
    developer/
    reviewer/
    qa/
  skills/
    regression-check/
      SKILL.md
      input.schema.json
      output.schema.json
      cases/
  fixtures/                   # sample issues, repository and role replies
  tests/                      # recovery, authorization and handoff tests
  compose.yaml                # localhost demo with networking disabled for workers
  .gitignore                  # exclude local state, credentials and run artifacts
```

The planned setup wizard will offer three [autonomy presets](docs/demo-contract.md#autonomy-and-git-delivery). Supervised keeps a local patch by default. Autonomous delivers each reviewed and tested revision to the task's own branch without repeated Git prompts. Autonomous + PR also maintains one draft pull request. The owner controls the repository and allowed branches, retains final acceptance and decides when to merge. Today's offline setup makes no Git writes.

In the setup wizard, select an issue source, agent profiles, skill versions and a runner. Preview the resulting permissions per role before saving. Keep credential references in a separate operator-managed store. Generate a repeatable, non-interactive configuration for the same choices. Reject non-demo credentials in demo mode.

The first live adapter should target a disposable sample repository with one known failing test. Use a typed model interface for proposing a patch and separate fresh sessions for review and QA. Run the tests through a restricted tool outside the model. Compare a clean baseline and the candidate under the same test profile. Keep the model provider replaceable. Report model failures separately from application failures and simulated results.

## Execution contract

| Object | Key fields |
|---|---|
| Work item | `provider`, `workspace_id`, `issue_id`, `input_revision`, `repository_id`, `base_ref`, `allowed_paths`, `criteria`, `dependencies`, `test_profile` |
| Batch approval | `batch_id`, immutable task list and scope digest, actor, policy and skill versions, limits, expiry and single-use decision ID |
| Run | `run_id`, `batch_id`, `task_id`, attempt, state, deadline, lease and fencing token, graph version |
| Evidence | `run_id`, `stage`, `candidate_id`, agent and tool identities, artifacts, typed result, measurements and redacted reason |
| Decision | `decision_id`, actor, action, scope, candidate, timestamp and reason. Approval to run, acceptance of a candidate and any later release are separate events |

Use one workflow thread per attempt with a stable `thread_id`. Record a unique work key for the authorized attempt. Acquire the worker lease transactionally. A stale worker loses write access when its fencing token changes. Recheck approval, expiry, budget, repository policy and the relevant task revision before each effect. Only changes to the task’s authorized inputs invalidate its revision. An automated status update must not invalidate its own job.

Freeze the candidate after developer checks. Review and QA each use a fresh session and a read-only candidate. The runner validates structured responses against test artifacts and the frozen candidate identifier. A changed artifact invalidates earlier verdicts. A security finding stops the affected path before QA.

Use a [LangGraph interrupt](https://docs.langchain.com/oss/python/langgraph/interrupts) for owner decisions and release the execution slot while waiting. Resuming can re-enter the node from the beginning. Keep the decision node free of irreversible effects. Write outgoing intents to a transactional outbox with a unique effect key. Reconcile the destination before retrying an ambiguous write. If the destination cannot prove the outcome, pause that write and show the operator what needs checking. A checkpoint alone cannot guarantee exactly-once delivery across services.

## From issues to scheduled work

[Preview a shift](docs/plan.md) with `uv run --offline --locked nightshift plan`. Compare Strict Schedule and Continuous Work on the same seven synthetic issues. Inspect proposed branches, checks, approval digests, queue order and reasons for holding work. The preview has no execution authority.

[Try the versioned issue form](docs/issue-form.md) against recorded GitHub pages. Inspect stable candidate ordering, input revisions and refusal reasons without credentials. The [read-only GitHub adapter](docs/github-intake.md) can also poll an approved sandbox and recheck a single nomination with a short-lived installation grant. [Replay signed events locally](docs/webhook-replay.md) to verify reconciliation and deduplication without exposing a server.

**One source of truth per project.** A tracker adapter reads tasks, normalizes revisions, lists eligible candidates and reconciles handoffs. The graph supplies a suggested change. A separate service checks current permissions and status before writing. A view or mirror never starts a second job.

| Trigger | Proposed entry point | Allowed outcome |
|---|---|---|
| Local fixture | CLI, offline mode | Reproduce an event sequence in a disposable workspace |
| GitHub issue | [GitHub Issues](https://docs.github.com/en/issues/tracking-your-work-with-issues/learning-about-issues/about-issues), optional [Projects board](https://docs.github.com/en/issues/planning-and-tracking-with-projects/learning-about-projects/about-projects) | An issue form captures scope, examples and test expectations. A label nominates a candidate. It cannot grant execution |
| Jira issue | Later adapter for [JQL search](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-search/) and [transitions](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/) | Apply a project-specific field map. Read-only first. An adapter failure leaves the tracker authoritative |
| Scheduled window | Trusted server scheduler with a time zone and explicit end time | Start only approved, independent, unexpired work. Persist UTC deadlines across restarts. Deduplicate repeated local times |
| Operator | Authenticated status and decision API | View evidence, approve one batch, pause it or request changes on one candidate. A human accepts the result in the designated tracker |

For the first connected milestone, scope a [GitHub App](https://docs.github.com/en/apps/creating-github-apps/about-creating-github-apps/about-creating-github-apps) to a sandbox repository with read-only issue access. App credentials stay in the adapter. Use [installation tokens](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation) for service calls. Filter out pull requests from [issue endpoint responses](https://docs.github.com/en/rest/issues/issues). Reconcile on a timer. If webhooks are enabled, [verify the signature](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries), [deduplicate deliveries](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks) and re-fetch the issue. Changes to labels or comments never constitute approval.

Keep the issue open while the candidate awaits a maintainer. Avoid [automatic closing links](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/linking-a-pull-request-to-an-issue) in generated material. Treat unexpected closure as a reconciliation event, not evidence that the authorized person accepted this candidate. Enable optional write-back only after testing the allowed operations separately. An issue write permission may cover more actions than the workflow needs. Enforce the smaller set at the broker too.

### Authentication and containment

- The offline demo consumes synthetic decisions only. A server deployment must reject fixture identities and replay credentials. For a live installation use a trusted identity provider with [fresh confirmation of sensitive actions](https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html), operator and viewer permissions, short sessions and revocation. Bind each decision to its exact scope, actor and expiry. HTTP signatures authenticate deliveries, not the human decision.
- Distinguish the operator identity, the tracker app and each job identity. A worker receives an expiring grant for one task, one operation set and one workspace. No broad personal tokens, host sockets, unrestricted shell endpoints or direct network access. Apply resource limits and isolation outside the model.
- Treat issue text, source files, dependencies and model replies as [untrusted data](https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html). Never load tool configuration supplied by an issue. Keep passwords, raw prompts, personal data and full tool output out of reports, checkpoints and traces. Retain private artifacts separately with explicit access and expiry.
- Run public CI against fixtures with minimal read-only permissions. Do not mix [untrusted pull request code and secrets](https://docs.github.com/en/actions/reference/security/secure-use). A live integration test uses a separate approved environment with synthetic data. No production service is part of the demo.

## What makes the project worth showing

A reviewer should be able to inspect one run from input to decision. The first public version should ship with an English quickstart, a short architecture decision record, a threat model, setup and recovery instructions, a reproducible demo, an example morning report, CI and a brief screen recording. Publish only original material cleared for sharing.

| Milestone | Demonstrable result | Failure case to include |
|---|---|---|
| 1 · Offline graph | A clean checkout reproduces the three fixture outcomes after setup. Run tests without secrets | Restart after review, duplicate intake, invalid profile, expired approval, missing QA and a stale candidate |
| 2 · Tracker | Read one issue from an isolated GitHub repository into a dry-run plan | A forged delivery, unrelated repository, injected instruction or duplicate webhook cannot start a job |
| 3 · Live sandbox | One real model-assisted patch, a failing test before the change, a passing test after it, independent review and QA, and an owner decision | Request changes, change the patch and verify the old verdict cannot be reused. Interrupt the runner and verify that no second job starts |
| 4 · Self-hosted pilot | Start a bounded window, disconnect the client and collect a report after the window ends | Stop on a shared safety failure, continue past an item-specific blocker and prevent work beyond the deadline |

**Demo recording, 90 seconds.** Show the input issue and four role definitions, then the scoped approval. Interrupt the worker after review. Restart it and show the preserved candidate ID and single review record. Show the skipped dependency, the next task and the human decision. End with the regression test and a link to the reproducible report. Mark time skips and simulated runs explicitly.

**Evidence to publish.** Give the fixture version, test command, number of attempts, recovery outcomes and observed duplicate effects. Report separate live results with the trial size, model configuration, total time, usage and acceptance rate. Keep a failed example and its fix. Avoid extrapolating from a synthetic demo to business savings.

### LinkedIn project description

**For the design stage**

> Designed a self-hosted workflow for coordinating specialized coding agents with independent review, QA and human acceptance. Defined a Python and LangGraph architecture, per-role permissions, issue-tracker adapters and repeatable recovery tests for interrupted overnight work.

**After the live sandbox and recovery tests pass**

> Built a Python and LangGraph service that turns approved GitHub issues into reviewable patches. I separated developer, reviewer and QA permissions, added resumable execution and tested recovery after a worker restart. The demo shows how a blocked task frees the queue and why a changed patch needs fresh review.

Add a repository link, a demo and one measured result after reproducing it. List technologies actually implemented and tested. Keep planned adapters and performance targets in the roadmap.
