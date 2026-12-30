# Night Shift morning report

**SIMULATED** / `sample-v1` / 2026-01-01 22:00 to 2026-01-02 07:00 UTC

Recorded role replies and simulated costs. Token usage is unknown.
Active minutes exclude waiting. Only the owner can accept a candidate.

| Task | Coordinator | Developer | Reviewer | QA | Minutes | Returns | Retries | USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 11 | 2 | 10 | 4 | 4 | 20 | 0 | 0 | 0.30 |
| 12 | 1 | 0 | 0 | 0 | 1 | 0 | 0 | 0.05 |
| 13 | 1 | 6 | 3 | 2 | 12 | 0 | 0 | 0.20 |
| Night | 4 | 16 | 7 | 6 | 33 | 0 | 0 | 0.55 |

## Task 11 | Awaiting owner (candidate A)

Independent review and QA passed.
- Recovery was not needed.
- Review the candidate and accept or request changes.
- Evidence `review-A`, `stable-ties`
- [ ] Confirm the order b, a, z and stable ties.

## Task 12 | Blocked

Profile missing after one registry lookup.
- Recovery was unresolved.
- Supply or authorize the requested profile.
- [ ] Confirm no row was imported and no patch was created.

## Task 13 | Awaiting owner (candidate C)

Independent review and QA passed.
- Recovery was not needed.
- Review the candidate and accept or request changes.
- Evidence `review-C`, `empty-summary`
- [ ] Confirm count and total are zero and mean is null.
