# A read-only work item

An issue nominates work. Only a separate, trusted owner decision can authorize a revision. The tracker interface exposes a single read operation, `poll()`, returning ordered candidates and fixed refusal reasons. No issue, label, title, comment or instruction can select a branch, command, credential or delivery mode.

## Example GitHub issue form

This example is inactive. A maintainer can put the following YAML into an issue template in a disposable repository. Add the team label `ns-dev` and the readiness label `ready` to an open issue when appropriate. Keep the textarea free of code fences. GitHub renders the field label as a heading.

```yaml
name: Plan a Night Shift task
description: Describe the scope for a read-only preview.
body:
  - type: textarea
    id: scope
    attributes:
      label: Night Shift v1
      description: Fill in the TOML fields below. Enter none in quotes for an unset date.
      value: |
        schema_version = 1
        paths = ["src/sorting.py"]
        criteria = ["Keep the input order for equal priorities."]
        dependencies = []
        test_profile = "unit"
        priority = 2
        scheduled = "2026-12-31"
        due = "2027-01-03"
    validations:
      required: true
```

For manual entry, paste this whole body into an issue.

```text
### Night Shift v1

schema_version = 1
paths = ["src/sorting.py"]
criteria = ["Keep the input order for equal priorities."]
dependencies = []
test_profile = "unit"
priority = 2
scheduled = "2026-12-31"
due = "2027-01-03"
```

All fields are required. Dates use the calendar format `YYYY-MM-DD` or the explicit string `"none"`. The proposed start and due date are separate inputs. Priority runs from 0 (highest) to 3. Dependencies are positive issue numbers in the same repository. A trusted snapshot of completed prerequisites controls eligibility. Paths must match the policy's exact, portable file names. A profile identifies a preconfigured check. Criteria remain untrusted data and should stay out of public diagnostics.

## Try two synthetic pages

From the checkout after installation, run this with the project's Python environment. No network or service credentials are involved.

```python
import json
from pathlib import Path
from nightshift.tracker import IntakePolicy, RecordedTracker

policy = IntakePolicy(
    schema_version=1,
    repository="example/demo",
    repository_id=123,
    allowed_paths=("src/sorting.py",),
    test_profiles=("unit",),
)
pages = json.loads(Path("tests/golden/issues-v1.json").read_text(encoding="utf-8"))
snapshot = RecordedTracker(policy, tuple(map(tuple, pages))).poll()
assert [item.number for item in snapshot.items] == [2, 1]
assert snapshot.refused[0].reason == "pull request"
print(snapshot.items[0].input_revision)
```

The [fixture](../tests/golden/issues-v1.json) represents two pages from one pinned repository. An adapter must verify the numeric repository ID separately when the Issues endpoint returns only the repository URL. The mapper checks this exact URL and rejects conflicting embedded repository identities. Labels match case-insensitively. The default mapping requires exactly one of `ns-dev` and `ns-marketing` plus `ready`. Customize these names in the trusted intake policy.

The canonical key combines provider, workspace (GitHub repository ID) and immutable issue ID. Map mirrors explicitly in the trusted policy. A mirror only references its canonical key. Its contents cannot substitute for the canonical source. Repeated pages collapse identical nominations. Conflicting versions, unmet dependencies and missing fields hold the affected item. Candidates sort by priority then issue number.

The input revision is the SHA-256 digest of normalized planning fields. Paths and dependency numbers are treated as sets. Criteria retain their order. A changed scope, schedule, team or base requires a new decision. Display-only metadata such as the title, comments and timestamps does not affect the revision. Recheck the latest snapshot and trusted policy before relying on a nomination. This contract does not implement a grant or run a worker.
