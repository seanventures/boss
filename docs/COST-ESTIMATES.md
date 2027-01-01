# Pre-work cost estimates (G10)

BOSS prices a described piece of work **before** it runs: low / expected / high cost per
pipeline stage, judged against the budgets that govern spend, stored on the run it becomes, and
compared with what the run actually spent once it settles.

One engine module is the source: `engine/boss_engine/services/cost_estimates.py`.

## Asking for an estimate

```
POST /v1/estimates
{"project_id": "...", "title": "...", "instructions": "...", "workflow_key": "..."}
```

Answers (all money in USD micros):

```json
{
  "basis": "history",            // or "pricing_table"
  "scope": "project",            // where the history came from: "project" or "install"
  "runs": 5,                     // samples read
  "low_usd_micros": 900000, "expected_usd_micros": 2000000, "high_usd_micros": 4100000,
  "stages": {"plan": {...}, "build": {...}, "review": {...}, "acceptance": {...}, "deploy": {...}},
  "budget": {"warning": null, "refusal": null}
}
```

Reading it needs `budget:read` on the project, like every other budget read.

## How the estimate is computed

**History first.** The cost ledger's past builds of the project — `llm_calls`, the per-call
ledger that `cost_receipts` settle from — give one sample per settled build (`completed` or
`failed`, the last 120 days, newest 12). A call that ran on a subscription keeps its list price
on the ledger, so subscription history still prices work; a build that spent nothing is not a
sample. Low / expected / high are the 20th / 50th / 80th percentiles, exactly as
`workflow_costs` ranges a workflow. When the project has fewer than 2 samples the scope widens
to the whole install (`scope: "install"`).

**The static pricing table when history is thin.** With no usable history the estimate prices
typical per-stage token counts (`DEFAULT_STAGE_TOKENS`) at the in-repo, provider-generic
per-model price table (`openai_adapter.PRICE_PER_MTOK`, extended per install via
`BOSS_MODEL_PRICES_JSON`) — at the project's routed model when that is readable, else the
table's default rate. Nothing is ever fetched live. A table-priced guess is wide and says so:
low is 0.4× and high 2.5× the expected figure, and `basis` reads `pricing_table`.

## Stages

The reported stages are the pipeline's real phases, folded from the stage names the ledger
records (`code_agent.WRITING_STAGES` / `REASONING_STAGES`):

| Reported     | Recorded stages                                                               |
|--------------|-------------------------------------------------------------------------------|
| `plan`       | `standards`, `spec`, `plan`, `design`, `review_plan`, `meeting`               |
| `build`      | `write_tests`, `implement`, `solo`, `repair`, `guest`, anything unknown        |
| `review`     | `review_code`, `security_check`, `consistency_check`, `check_tests`, `review_panel`, `quality` |
| `acceptance` | `acceptance_check`, `acceptance`                                              |
| `deploy`     | `deploy`, `redeploy`, `smoke`, `pr`, `delivery`, `release`                    |

History splits the totals by where the money really went; the fallback uses the per-stage token
profile. Each stage carries its own low / expected / high, and they sum to the totals.

## Budget interaction

The expected figure is judged with the budgets' **own** semantics — nothing new is invented:

* **Scoped budgets** (`scoped_budgets`, Govern › Limits): a `hard_stop` policy the expected cost
  would take past its cap **refuses** the work (a hard stop "refuses NEW work once the cap would
  be passed"); crossing a policy's `warn_pct` is a **warning**.
* **Project caps** (the budget policy's day/month caps and the project's monthly limit), with
  the `at_limit` choice (`spend_limits`): under `stop` an expected cost that would pass a cap is
  a **refusal**; under `pause` it is a **warning** (the work starts and then waits at the cap,
  as it always has); `cheaper` says nothing. Crossing the policy's `soft_cap_pct` warns.

`POST /v1/estimates` returns the judgement as data (`budget.warning` / `budget.refusal`).
Creating a code task enforces it: a **fresh** start whose expected cost would pass a hard stop
is refused with a clear 422 (`cost_estimates.EstimateRefused`, surfaced by `POST
/v1/code-tasks` like every other preflight rejection) **before anything is written**. A retry,
repair round or continuation is running work finishing and is never refused here — the
reservation-time and stage-boundary checks (`build_budget`, `scoped_budgets.after_call`) still
govern it. A warning never blocks; it is stored with the estimate and emitted as the
`cost_estimate.budget_warning` event.

## Stored on create, shown on the start card

Every non-simulated code task created through `start_code_task` (the one door: the API's
`POST /v1/code-tasks`, the MCP `create_code_task` tool, the console) computes its estimate and
stores it at `finalize_ctx.cost_estimate` — additive, no migration, returned by every run
reader.

The console's start card (New work) shows the range in its footer — "Estimated: $0.40–$1.80" —
from the plan estimate's `usd_low`/`usd_high` (`project_experience/new_work.estimate`): the
workflow's own run history when the project has any, the pricing-table fallback before that.

## Estimate vs actual (variance)

```
GET /v1/estimates/variance?project_id=...[&run_id=...]
```

For settled runs (`completed` / `failed` / `cancelled`) that stored an estimate, each row
carries:

* `actual_usd_micros` — the run's list-price spend from `llm_calls` (the units the estimate is in);
* `settled_usd_micros` — the money settled on `cost_receipts` under the build's receipt key
  (`code_task:<run_id>`, `build_budget.receipt_key`);
* `variance_usd_micros` / `variance_ratio` — actual against `expected`;
* `within_range` — whether the actual landed inside the low–high range.

The summary counts how many estimates held (`within_range`), so estimate quality is a number,
not an impression.

## Tests

* `engine/tests/test_cost_estimates_g10.py` — estimation from seeded history, the pricing-table
  fallback, the warn threshold, the hard-stop refusal (judgement and create door), the estimate
  stored on create, variance after settlement.
* `apps/api/tests/test_cost_estimates_api.py` — `POST /v1/estimates` (history and fallback), the
  budget judgement over HTTP, `GET /v1/estimates/variance`.
* `apps/web/tests/start-card-estimate-range.test.ts` — the start card's range line.
