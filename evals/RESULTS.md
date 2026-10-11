# Atlas evaluation results

Generated 2026-10-11T18:59:05-0400 · repo commit `6245446` · baseline commit `3873cb1` · model `openai/gpt-oss-120b` (Groq free tier).

Every number below is computed by `evals/report.py` from the raw per-run records in `evals/results/*.jsonl` (one line per run, including failures). Nothing is rounded up; proportions show exact k/n and a 95% Wilson interval; failed runs count against the system and are never dropped. The only runs removed from the data are ones invalidated by a defect in the harness itself; they are kept in a separate file and listed under "Data-quality events" below.

## 0. Completion status (read this first)

The free Groq tier allows 200,000 tokens/day and 8,000 tokens/minute for this model, and NewsAPI's free tier allows 100 calls/day. The full suite specified needs well over 1M tokens, so evals run in priority order, resumably, and **anything not yet run is listed as such, not estimated.**

| Eval | Completed / planned |
|---|---|
| 1 Routing (40 queries x 3 runs) | 120/120 |
| 2 Latency (7 mixed queries x 2 variants x 5 runs) | 0/70 |
| 3 Risk rules (30 proposals) + date normalization (20 strings) | 30/30 + 20/20 (deterministic) |
| 4 HITL integrity (20 proposals via real API) | 20/20 run |
| 5a Baseline comparison: multi-agent runs (23 queries x 3) | 4/69 |
| 5b Baseline comparison: single-agent runs (23 queries x 3) | 3/69 |
| 6 Tracing / tokens / cost | LangSmith NOT enabled (no key in environment); local per-call accounting used |

## 1. Routing eval (supervisor node only)

**How computed.** The real `supervisor_node` (pulled from the compiled graph, no tools executed) is called 3 times per query with a single `HumanMessage`. A prediction is correct only if the *set* of routes equals the labeled set exactly. Per-route precision/recall are micro-averaged over all completed runs (a failed call counts as a miss for every expected route and produces no false positives).

- Exact-match accuracy (run level): **120/120 = 100.0% (95% CI 96.9-100.0)**; failed calls: 0
- Queries exactly correct in all 3 runs: 40/40 = 100.0% (95% CI 91.2-100.0) (of 40 queries with 3 completed runs)
- Consistency, identical route set in every run of a query: 40/40 = 100.0% (95% CI 91.2-100.0)
- Consistency, pairwise agreement between runs: 120/120 = 100.0% (95% CI 96.9-100.0)
- Supervisor call latency (s): p50 0.41, p95 0.69, n=120; mean tokens/call 436.3

| Route | TP | FP | FN | Precision | Recall |
|---|---|---|---|---|---|
| weather | 48 | 0 | 0 | 48/48 = 100.0% (95% CI 92.6-100.0) | 48/48 = 100.0% (95% CI 92.6-100.0) |
| news | 45 | 0 | 0 | 45/45 = 100.0% (95% CI 92.1-100.0) | 45/45 = 100.0% (95% CI 92.1-100.0) |
| itinerary | 36 | 0 | 0 | 36/36 = 100.0% (95% CI 90.4-100.0) | 36/36 = 100.0% (95% CI 90.4-100.0) |

| Category | Exact-match accuracy |
|---|---|
| weather | 30/30 = 100.0% (95% CI 88.6-100.0) |
| news | 30/30 = 100.0% (95% CI 88.6-100.0) |
| itinerary | 24/24 = 100.0% (95% CI 86.2-100.0) |
| mixed | 21/21 = 100.0% (95% CI 84.5-100.0) |
| chitchat | 15/15 = 100.0% (95% CI 79.6-100.0) |

**Read with care:** a perfect score on 40 author-written queries (only 9 marked `hard`) mostly shows there are no gross routing errors on clear-cut phrasing. It is weak evidence about ambiguous or adversarial requests (e.g. a trip request with no dates, or travel advice that is not weather or news), which this set barely contains and which were not run.

Every misrouted run:

_None._

## 2. Latency: parallel fan-out vs sequential

**No latency data exists yet (0/70 runs).** The free-tier daily token cap (200K tokens/day) was used up by the higher-priority evals (routing, HITL, partial comparison) before this one could start, so there is **no parallel-vs-sequential number to report and none is estimated.** The runner (`evals/eval_latency.py`) is implemented and resumable; its graph construction and the sequential-variant lock were checked offline (a `--runs 0` dry run builds both graphs; the lock serializes two 0.5 s tasks to 1.02 s), but it has **not** yet executed a real timed run, so expect to shake out bugs on its first live run. One real data point does hint at the mechanism: a parallel multi-agent run (`compare_multi m02|1`) hit 6 per-minute rate-limit retries and took ~80 s because fan-out concentrates tokens into a few seconds against the 8K tokens/minute cap. That is a single observation, not a latency result.

## 3. Risk rules and date normalization (deterministic, no LLM)

**How computed.** 30 author-written proposals (15 seeded risky across rules R1 past start, R2 end<start, R3 overlap with an existing same-city trip, R4 >21 nights; 15 clean, including boundary and near-miss cases). `risk.assess_itinerary_risk` is called directly against a throwaway SQLite DB; fired rules are decoded from the returned reason strings. Dates are stored as offsets from the run date so the set is date-independent. Level is checked too (R1/R2 -> high, R3/R4 -> medium).

| Rule | TP | FP | FN | Precision | Recall |
|---|---|---|---|---|---|
| R1 | 4 | 0 | 0 | 1.00 | 1.00 |
| R2 | 3 | 0 | 0 | 1.00 | 1.00 |
| R3 | 5 | 0 | 0 | 1.00 | 1.00 |
| R4 | 4 | 0 | 0 | 1.00 | 1.00 |
| overall (rule instances) | 16 | 0 | 0 | 1.00 | 1.00 |

- Risky proposals flagged at all: 15/15; clean proposals falsely flagged: 0/15
- Exact rule-set match: 30/30; risk level correct: 30/30; failing cases: []


**`_normalize_date`** on 20 strings: **19/20 = 95.0% correct** (17/18 excluding 2 cases flagged ambiguous in the test set). Failing: ['d15'].

- **d15** `Feb 29`: expected {'iso': '2028-02-29'}, got None (error: start_date "Feb 29" could not be parsed as a date. Use a format like "2026-05-05" or "May 5, 2026".). year-less leap day should resolve to the next leap year (the code has leap handling in _with_year)

### Documented fix: R3 city normalization (before / after)

The first run (`evals/results/risk_and_dates_before_fix.json`, repo commit `6245446`) failed case **r04** (`Lisbon, Portugal` vs an existing `Lisbon` trip): R3 compared city strings by exact casefold, so the overlap was missed. `backend/risk.py` now compares a normalized key (casefold, whitespace collapsed, anything after the first comma dropped) and `backend/tests/test_risk.py` covers it. The test set and cases were **not** changed between runs; only the code under test was. Because the fix was made after seeing this failure, the 'after' numbers are not a blind measurement of R3. Known trade-off: `Paris, FR` and `Paris, TX` now compare equal (an extra warning, not a missed one); no case in this set exercises that.

| Metric (precision / recall) | Before fix | After fix |
|---|---|---|
| R1 | 1.00 / 1.00 | 1.00 / 1.00 |
| R2 | 1.00 / 1.00 | 1.00 / 1.00 |
| R3 | 1.00 / 0.80 | 1.00 / 1.00 |
| R4 | 1.00 / 1.00 | 1.00 / 1.00 |
| overall (rule instances) | TP 15 FP 0 FN 1  1.00 / 0.94 | TP 16 FP 0 FN 0  1.00 / 1.00 |
| risky flagged at all | 14/15 | 15/15 |
| clean falsely flagged | 0/15 | 0/15 |
| exact rule-set match | 29/30 | 30/30 |
| `_normalize_date` correct | 19/20 | 19/20 |

**d15 (`Feb 29`, no year) is unchanged and still counted as a miss.** Its rejection is now documented as intentional behavior in the README and pinned by `backend/tests/test_dates.py`, but the eval's original expectation (resolve to the next leap year) was not edited to make the score look better. Mechanism, for the record: `_normalize_date` parses with two default years (1904, 1905) to detect a missing year; dateutil raises on the non-leap default, so the input is rejected before the leap-year roll-forward in `_with_year` can run. That branch is therefore unreachable for this input.


## 4. Human-in-the-loop integrity (real API, 20 proposals)

**How computed.** `backend/main.py` runs as a subprocess against an isolated SQLite DB. For each proposal the harness calls `POST /chat/stream` (expects `pending_approval`), checks the DB is unchanged, then calls `POST /approve` with approve / edit / reject (8/6/6 planned). It then reads SQLite directly. A proposal passes only if all applicable checks pass; one that never reached `pending_approval` is a failure.

- **Passed all checks: 20/20** (planned 20); reached `pending_approval`: 20/20
- Orphan `itinerary_items` rows with no matching approved/edited audit row: **0**; item rows = 14, audit rows = 20; item-row count equals approve+edit count: True

| Action | n | passed |
|---|---|---|
| approve | 8 | 8 |
| edit | 6 | 6 |
| reject | 6 | 6 |

Each check is counted only over the proposals it applies to (e.g. `no_item_written` applies to rejects only):

| Check | passed / applicable |
|---|---|
| approve_stream_completed | 20/20 |
| audit_final_equals_final | 14/14 |
| audit_proposed_equals_shown | 20/20 |
| audit_row_exactly_one | 20/20 |
| decided_at_set | 20/20 |
| decision_matches_action | 20/20 |
| edit_differs_from_proposal | 6/6 |
| exactly_one_item_row_equals_final | 14/14 |
| final_fields_null | 6/6 |
| no_item_written | 6/6 |
| no_write_before_approval | 20/20 |
| reached_pending_approval | 20/20 |


## 5. Baseline: original single ReAct agent (3873cb1) vs current multi-agent

**How computed.** Same weather (10), news (10) and weather+news mixed (3) queries, same model, same MCP server. The baseline is the unmodified code from a separate worktree at `3873cb1` (4 tools, one ReAct loop). Itinerary queries are excluded (baseline has no such tool). Coverage is judged by `evals/reply_coverage.py`, grounded in what the tools returned in that run: weather is covered if the reply states a temperature within 0.51 of a returned value; news is covered if the reply reuses >=60% of the distinctive words of a returned headline. Runs where a tool returned no usable data are *unevaluable* and excluded from the coverage denominator (counted separately). The two systems were run in separate time blocks, not interleaved.

### multi-agent (n_runs=4)

- Errors: 0; retries: 6; tool calls 12, tool errors 0
- Latency s, all runs: n=4 p50 4.88 p95 68.71 mean 23.49; zero-retry runs only: n=3 p50 4.68 p95 5.05
- Mean tokens/request 8867.0 (in 6592.0, out 2276.0); list-price cost/request $0.002354
- **Mixed weather+news: reply covers every part: 3/4 = 75.0% (95% CI 30.1-95.4)** (+0 of 4 mixed runs unevaluable)
  - weather: tool called in 4/4 = 100.0% (95% CI 51.0-100.0); covered when evaluable 4/4 = 100.0% (95% CI 51.0-100.0)
  - news: tool called in 3/4 = 75.0% (95% CI 30.1-95.4); covered when evaluable 3/4 = 75.0% (95% CI 30.1-95.4)

| Category | n | p50 s | p95 s | mean s | tool calls/run | LLM calls/run | tokens/run |
|---|---|---|---|---|---|---|---|
| mixed | 4 | 4.88 | 68.71 | 23.49 | 3.0 | 7.0 | 8867.0 |

### baseline-agent (n_runs=3)

- Errors: 0; retries: 0; tool calls 6, tool errors 0
- Latency s, all runs: n=3 p50 3.70 p95 4.58 mean 3.70; zero-retry runs only: n=3 p50 3.70 p95 4.58
- Mean tokens/request 4787.0 (in 3647.0, out 1140.0); list-price cost/request $0.001231
- **Mixed weather+news: reply covers every part: 3/3 = 100.0% (95% CI 43.8-100.0)** (+0 of 3 mixed runs unevaluable)
  - weather: tool called in 3/3 = 100.0% (95% CI 43.8-100.0); covered when evaluable 3/3 = 100.0% (95% CI 43.8-100.0)
  - news: tool called in 3/3 = 100.0% (95% CI 43.8-100.0); covered when evaluable 3/3 = 100.0% (95% CI 43.8-100.0)

| Category | n | p50 s | p95 s | mean s | tool calls/run | LLM calls/run | tokens/run |
|---|---|---|---|---|---|---|---|
| mixed | 3 | 3.70 | 4.58 | 3.70 | 2.0 | 3.0 | 4787.0 |

**Reading this honestly.** On the 4 multi-agent and 3 baseline runs of the weather+news queries: the single agent covered every part in 3/3 runs, the multi-agent graph in 3/4. Median latency on zero-retry runs: baseline 3.70 s vs multi-agent 4.68 s. Mean tokens per request: baseline 4787 vs multi-agent 8867 (the multi-agent mean includes `m02|1`: 18852 tokens, 6 rate-limit retries; see raw rows). **On these queries the multi-agent graph is not better; it is: slower (zero-retry median), more tokens per request, lower full-coverage rate.** With n this small none of this supports a conclusion in either direction, and it says nothing about weather-only, news-only or itinerary queries, which are the cases where a router could plausibly help.

**Raw per-run rows (every completed comparison run, nothing filtered):**

| system | run | latency s | retries | tool calls | tool errors | LLM calls | tokens | all parts covered | manual override | error |
|---|---|---|---|---|---|---|---|---|---|---|
| multi | m01 run 0 | 5.09 | 0 | 2 | 0 | 6 | 6125 | True |  |  |
| multi | m02 run 0 | 4.68 | 0 | 1 | 0 | 5 | 5561 | False |  |  |
| multi | m02 run 1 | 79.94 | 6 | 6 | 0 | 10 | 18852 | True | yes |  |
| multi | m03 run 0 | 4.27 | 0 | 3 | 0 | 7 | 4931 | True |  |  |
| baseline | m01 run 0 | 3.70 | 0 | 2 | 0 | 3 | 4897 | True |  |  |
| baseline | m02 run 0 | 4.68 | 0 | 2 | 0 | 3 | 6154 | True |  |  |
| baseline | m03 run 0 | 2.74 | 0 | 2 | 0 | 3 | 3311 | True |  |  |

## 6. Tokens, cost, tool errors, retries

**LangSmith was not enabled**: no `LANGSMITH_API_KEY`/`LANGCHAIN_API_KEY` existed in the environment, and the harness only ever reads the key from the environment (never printed or written). `evals/common.py::langsmith_status()` turns tracing on automatically when the key is present. In its absence every LLM call is recorded locally from Groq's own usage fields (the numbers LangSmith would show), and tool outcomes from LangChain callbacks (the same events a trace records). These are **not** LangSmith traces and have not been cross-checked against any.

- Full-graph requests counted (multi-agent comparison runs + parallel latency runs): 4
- Mean tokens per request: 8867.0 (input 6592.0, output 2276.0)
- Mean cost per request at list price ($0.15/M in, $0.6/M out): $0.002354 (actual spend on the free tier: $0)
- Tool-error rate: 0/18 = 0.0% (95% CI 0.0-17.6). An error is an exception, an `Error:` string returned by a tool, or `status=error`. 0 `GraphInterrupt`s (the intentional approval pause) are counted separately and are not errors.
- Groq retries: 6 total, 69.3 s of backoff, by status/limit {'429/TPM': 6}
- Tokens spent by eval (all, incl. calibration): {'smoke': 423, 'calib0': 2520, 'calib1': 6767, 'routing': 52358, 'api_server(hitl)': 75764, 'compare_multi': 35469, 'unaccounted_baseline_runs_estimate': 7500, 'async-path-check': 235, 'compare_baseline': 14362}; total 195398 tokens over 303 LLM calls

## Data-quality events (everything that was discarded, corrected or estimated)

- **Discarded runs: 3** (kept verbatim in `evals/results/discarded_invalid_runs.jsonl`). Reason: harness defect, not a system result: retry/backoff and token accounting initially covered only the sync LLM path, so the first baseline attempt (async `ainvoke` path) recorded `llm_calls=0` and two of its runs died on un-retried per-minute 429s. Fixed (`_agenerate`/`_astream` wrapped), then the same 3 baseline queries were rerun.
- **Manual correction** `compare_multi.jsonl` `m02|1` `coverage.parts.weather.covered`: False -> True. Coverage checker v1 compared Celsius only. The reply states 72/58/73/58/79/66/66/56/73/56 °F, which correspond to the tool's returned 22.15/14.83/22.87/14.85/26.25/18.74/19.29/13.61/22.47/13.46 °C (converted values match within 1 °F; the model truncated some). Verified by reading the full reply. Checker upgraded to v2 (unit-aware); this record predates v2 and tool output was truncated in the record, so it cannot be re-scored automatically.
- **Estimated ledger entry**: the discarded baseline attempt consumed real tokens that were never recorded; a labelled 7,500-token estimate (`unaccounted_baseline_runs_estimate`) was added to the daily-budget ledger so the guard stays conservative. It is excluded from the per-request token averages above.
- Replies in the first 6 comparison records were stored truncated at 900 characters (their coverage verdicts were computed at run time on the full reply). Later records store up to 6000 characters plus the per-agent findings.

## Remaining work and rough cost

- Not yet run: routing 0, latency 70 runs, comparison 131 runs (both systems), HITL 0 proposals.
- **Rough estimate, not measured:** comparison ~481K tokens (weather runs at 2500, news-only at an *assumed* 4500, mixed at the measured median 5561) + latency ~389K (mixed median, itinerary queries may differ) = ~870K tokens. At 190K/day on the free tier that is about 4.6 more days; on a paid tier at list price (~65% input / 35% output) roughly $0.27. NewsAPI's 100 calls/day is a second, independent cap on the news-heavy runs.

## Known limitations

- **Author-written test sets.** All labels (routing, risk, dates, HITL plan, coverage rules) were written by the same people who know the implementation; expect optimism. The routing set mixes easy and `hard=true` cases, the risk/date sets include adversarial cases that did fail, but none of it is independent or blind.
- **Small n.** 40 queries x 3 runs, 20 HITL proposals, 5 latency runs per query/variant. Wilson intervals are shown and are wide; p95 on small n is essentially the maximum. Repeated runs of the same query are not independent samples of query difficulty.
- **Free-tier API variance and quotas.** 429s, queueing, and provider latency drift affect timings; retries/backoff are logged and their wait time is inside the reported latency (a zero-retry subset is also reported). Daily token and NewsAPI caps limit how much could run per day, see section 0.
- **One model.** Everything ran on the model in `backend/.env`. The baseline's prompt/tool wiring was written for a different (now retired) model, so the comparison measures 'original design on this model', not the original in its best case.
- **Latency is in-process.** It excludes HTTP/SSE and frontend time. The sequential variant is an eval-only lock around sub-agent execution (production code untouched); the order in which the lock is acquired within a step is not controlled.
- **Coverage is a heuristic** (temperature number match, headline-word overlap): English only, can miss paraphrase and can credit coincidences. It is meant to detect dropped parts, not quality.
- **Baseline and multi-agent were run in separate time blocks**, so provider speed drift between blocks is a confounder.
- **HITL linkage.** `itinerary_items` has no thread/audit foreign key, so item rows are matched to audit rows by value equality; the plan uses unique cities/dates to keep this unambiguous. The checks verify the persisted data, not the wording of the model's reply.
- **Tracing.** See section 6: LangSmith was not available, so token/tool numbers are locally recorded, not trace-derived.

## Reproduce

```bash
# prerequisites: backend/.venv (Python 3.11), mcp-server running on :8001, GROQ_API_KEY in backend/.env
backend/.venv/bin/python evals/eval_risk.py
backend/.venv/bin/python evals/eval_routing.py --runs 3
backend/.venv/bin/python evals/eval_hitl.py
backend/.venv/bin/python evals/eval_latency.py --runs 5
git worktree add --detach evals/.work/baseline 3873cb1
backend/.venv/bin/python evals/eval_compare.py --system multi --runs 3
backend/.venv/bin/python evals/eval_compare.py --system baseline --runs 3
backend/.venv/bin/python evals/report.py
# optional: export LANGSMITH_API_KEY=... before running to enable tracing
```
Each runner is resumable and stops cleanly at a quota limit (exit code 3); re-run the same command after the window resets.

