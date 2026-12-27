# Daily reward replay

One synthetic player earns 100 coins on each of two days. The first claim has two requests with different IDs. The bad build injects an extra ledger posting on the retry. The fixed build enforces one posting per claim again.

| Log and release | Ledger postings | Expected balance | Posted balance | Excess | Findings |
| --- | ---: | ---: | ---: | ---: | ---: |
| [normal](normal.jsonl) (1.0.0) | [2](normal.ledger.json) | 200 | 200 | 0 | 0 |
| [bad](bad.jsonl) (1.1.0) | [3](bad.ledger.json) | 200 | 300 | 100 | 1 |
| [fixed](fixed.jsonl) (1.1.1) | [2](fixed.ledger.json) | 200 | 200 | 0 | 0 |

Expected balance comes from the two entitlements. Posted balance is the sum of committed ledger entries. GameTrace receives only the event log when it analyzes the release.

## Event evidence

- bad / R001_DUPLICATE_REWARD — Quest daily-login granted 2 times for claim day-1
  - 2026-10-03T09:00:00+00:00 · evt-request-first · request-first · reward_granted for player player-replay-01 and quest daily-login, claim day-1
  - 2026-10-03T09:00:01+00:00 · evt-request-retry · request-retry · reward_granted for player player-replay-01 and quest daily-login, claim day-1

## Version comparisons

| Releases | Status | Count | Rule and incident fingerprint |
| --- | --- | ---: | --- |
| normal → bad | new | 1 | R001_DUPLICATE_REWARD (e412161be27ad93ce6d6ac8d9d3b9a905aad4871b0063cba59f5464471ee95a7) |
| normal → bad | resolved | 0 |  |
| normal → bad | persistent | 0 |  |
| bad → fixed | new | 0 |  |
| bad → fixed | resolved | 1 | R001_DUPLICATE_REWARD (e412161be27ad93ce6d6ac8d9d3b9a905aad4871b0063cba59f5464471ee95a7) |
| bad → fixed | persistent | 0 |  |

The second day has its own claim instance even though the quest and player repeat. Each event uses a fixed timestamp and synthetic latency. These results describe this single deterministic scenario.

To reproduce from the installed project, run
`python -m gametrace.reward_replay --output artifacts/reward-replay`.
Compare the first-day ledger entries with the two cited events, then verify that the fixed ledger still includes a posting for the next day.
