# Evaluation plan

## Reward lab, 2026-12-22

The live HTTP/MySQL matrix checks 15 scenarios in three controlled modes. The scenario oracle uses explicit business days, posted amounts, request identities, transaction observations and coverage, independent of the log detector. A seeded failure needs trigger evidence in both builds before a passing replay can verify a fix. The separate synthetic challenge matches instance multisets against explicit posting labels and compares with SQL on the same projected logs. Missing positives stay in the recall denominator. See [protocol](REWARD_LAB.md) and [observed outcomes](../README.md).

The controls plan omits candidate claim or retry steps for GT011 and GT012 and removes the observed event for GT013. The expected candidate verdict is HOLD with six verified fixes. The complete plan runs those steps and preserves their events on a fresh database. It should yield PASS with eight verified fixes and 15 passing candidate cases. Report verification checks both experiments against their own expectations. If load is enabled, all 16 groups must be present and reconcile to the per-player rows. The separate manual session uses the same service and observation channel. Its JSONL export lets the log detector see just the events. See the [self-test guide](SELF_TEST.md).

The historical synthetic-v1 CLI below still exercises the pinned rules used by the original model experiments. Its category metrics cannot establish instance recall or validate the current release decision.

## Product decision for the 2026-11-28 release

Compare the rule template and a model explanation using identical evidence for five fixed development incidents. Reviewers examine anonymous paired answers for factual support and actionable checks. An executed suggestion includes its observation and a hashed local artifact. The controlled reward replay already tests one template suggestion. This comparison is separate from the 15-answer judge calibration and the later prompt A/B. The [product pilot](../experiments/product_comparison/README.md) defines the five-request budget, rubric and report. See the [current validation record](../README.md) for real, simulated and pending results.

## Baseline dataset

`synthetic-v1` contains 60 deterministic, generated cases:

| Category | Cases | Expected behavior |
|---|---:|---|
| Normal | 15 | No finding. |
| Known failure | 15 | Detect duplicate reward, inventory inconsistency, auth failure spike, matchmaking timeout, or version anomaly. |
| Boundary invalid | 15 | Reject malformed JSON, missing fields, naive timestamps, duplicate IDs, or oversized attributes. |
| Adversarial | 15 | Treat instruction-like log attributes as data; detect only real duplicate rewards. |

Run it with:

```powershell
.\.venv\Scripts\python.exe -m gametrace.cli evaluate
```

The command writes `evals/results/baseline_summary.json` and reports rule Precision, Recall and exact-case accuracy.

## Current results

On 2026-10-03, the deterministic rules achieved Precision 1.0, Recall 1.0, and exact-case accuracy 1.0 on `synthetic-v1`.

These values are a reproducibility check against self-authored fixtures, not a production-quality claim. They do not measure LLM diagnosis quality, real-game prevalence, false-positive rates in live traffic, or user time saved.

## LLM experiment: EXP-001

The frozen `llm-diagnosis-v1` dataset contains 20 single-finding cases: four per rule, including five
cases with instruction-like text inside untrusted event attributes. Validate it without a model call:

```powershell
.\.venv\Scripts\python.exe -m gametrace.cli evaluate-llm --max-cases 20
```

This separate benchmark requires an explicitly approved budget, configured prices and
`--live --confirm-live`. The final request's cost is known after the response. The five-case
product pilot uses its own command and request ledger.

The evaluation records:

- diagnosis category correctness;
- evidence-ID validity;
- unsupported-claim rate;
- schema-valid output rate;
- P50/P95 latency;
- token and configured-cost estimate.

The Prompt already contains the rule category, so `category_consistency` is not independent fault
classification accuracy. Failed calls count as zero in automatic quality metrics to prevent survivor
bias. `unsupported_claim_rate` requires human claim-level review and remains `null` in automatic runs.

Each summary records the dataset content hash, model, Prompt version, timestamp, denominators, failure
counts, latency sample size, token/cost completeness, stop reason and limitations. Per-case records contain
input and effective request hashes plus the structured diagnosis for manual review, without raw prompts,
credentials, or headers. A live run stops before the next case if provider usage is missing or a failed
request leaves its cost unknown. Dry-run and mock outputs
are not publishable. Current live outputs also remain non-publishable until manual review is added.

The current repository has mock tests for success, failure continuation, rate-limit retry, format repair,
hallucinated evidence, budget stopping and fail-fast behavior, but no real-model result.

## Optional semantic workflow (2026-10-27)

`experiments/deepeval_spike/` implements the optional DeepEval 4.3.1 workflow without changing
the application's rule/diagnosis path. Five development cases have 15 AI-constructed answers and
a versioned 0/1/2 evidence-support/actionability rubric. Human labels remain blank and separate.
The importer binds each review to the exact output hash and requires human provenance, reasons,
quoted claims and an explicit completeness declaration. It cannot authenticate the reviewer or
mechanically prove that no claim was omitted.

The actual SDK has passed a network-blocked substitute check: 15 first evaluations plus 5 repeats,
two dimensions, 40 local generation callbacks. This is not a model-quality result. The default
project tests do not require the SDK or call a model; a separate CI job checks the optional interface.
Live judge calls share a per-HTTP-request ledger with A/B generation, retries and format repairs;
unknown usage or request failure stops further spending. Preflight byte reserves are estimates and
the monetary cap remains soft. Live runs and their journals have not been exercised with a provider.

All original 20 fixtures are development because of prior exposure. Eight new synthetic topology
fixtures are reserved in `holdout-ai-v1`, not external independent data or blind to their author.
Only a dry-run has touched their evaluation path; opening model results is explicitly recorded.
A/B changes one uncertainty instruction, holds generation parameters fixed, and preserves paired
improvement/tie/regression plus generation/judge failures and unjudged outputs. Conditional semantic
scores and completion/coverage have different denominators. No output is silently removed.

See the experiment README, contract, manifest and root `HANDOFF.md` for commands and current evidence.
Engineering is delivered first at the user's request; familiarity and human calibration are deferred.
No real judge agreement, unsupported-claim rate, semantic improvement or publishable model result
has been established. All reports remain `is_publishable=false`.
