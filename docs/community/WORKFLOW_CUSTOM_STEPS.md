# Custom steps: attempts, idempotency and retry signals

A custom step runs your own work: an MCP tool, or a skill (a built-in skill, an MCP tool skill, a
sandboxed command or an agent program). A workflow step can be tried more than once (see
[Workflow retries, timeouts and error paths](WORKFLOW_STEP_ERRORS.md)). A step that charges a
card, sends an email or creates a ticket must not do it twice when it is retried. So BOSS tells
every attempt which step it is part of and gives it a key that does not change between attempts.
The step can also tell BOSS to retry later, or not to retry at all.

## What every attempt is told

| Field | Example | Meaning |
|---|---|---|
| `run_id` | `wfr_3f9a…` | The workflow run. |
| `step_id` | `charge` | The step's id in the workflow. |
| `iteration` | `0` | Which pass of the step this is. Each `for_each` item and each loop pass has its own number. |
| `attempt` | `2` | This attempt's number, starting at 1. |
| `max_attempts` | `3` | How many attempts the step gets. |
| `idempotency_key` | `bsk_9c1e…` | An opaque key for `run_id:step_id:iteration`. It is **the same on every attempt** of the same piece of work. It is a keyed hash (HMAC) made with this install's server key, so it does not reveal the run or step. |

How each kind of step receives it:

- **An MCP tool** always gets `boss/idempotency_key`, `boss/attempt` and `boss/max_attempts` in
  the request's `_meta`, and the `Idempotency-Key` HTTP header. The tool's own arguments are not
  changed. BOSS's ids are sent only when the server's headers policy forwards run metadata
  (`forward: ["run_id"]`). Those ids are `boss/run_id`, `boss/step_id` and `boss/iteration` in
  `_meta`, and the headers `X-BOSS-Run-Id`, `X-BOSS-Step-Id` and `X-BOSS-Attempt`.
  `Idempotency-Key` is sent even when the policy says `allow: []`. It names nothing, and it is
  the only way a tool can avoid repeating a retried step. Everything else follows the policy.
- **A sandboxed command or an agent program** gets the environment variables `BOSS_RUN_ID`,
  `BOSS_STEP_ID`, `BOSS_ITERATION`, `BOSS_ATTEMPT`, `BOSS_MAX_ATTEMPTS` and
  `BOSS_IDEMPOTENCY_KEY`.
- **A built-in skill** finds it on its runtime context (`context.step_attempt`). An HTTP call
  that BOSS makes for the step to another service carries only `Idempotency-Key`.

These hold ids and counters only. Inputs, outputs and credentials are never put in them.

**The key only helps if the tool uses it.** BOSS does not undo or deduplicate what a tool does on
the far side. A tool that ignores `Idempotency-Key` does its work again on every retry. That
includes a call that timed out, where BOSS cannot know whether the work already happened. Pass
the key on to the system that does the work, or record it and refuse to do the same work twice.

The step's own retry policy (`max_attempts`, `retry_backoff`) is the only retry. BOSS does not
also retry the tool or skill inside an attempt, so the attempt number the tool sees is the
step's real attempt number.

## Telling BOSS to retry later, or not at all

A step can answer in one of two ways:

- **retryable(after=N)**: try again, but not sooner than N seconds (at most one day). The step's
  own `retry_backoff` still applies: BOSS waits for whichever is longer. This uses up one of the
  step's attempts, the same as any failure.
- **fatal(reason)**: no retry can fix this. BOSS uses none of the remaining attempts. The run goes
  to the step's `on_error` step, or the step is dead-lettered and the run stops there.

How to say it:

| Kind of step | Retry later | Never retry |
|---|---|---|
| MCP tool, as an error | `isError: true` with text starting `retryable(after=30): rate limited` | `isError: true` with text `fatal(card declined)` |
| MCP tool, structured | `isError: true` and `structuredContent: {"boss_step": {"outcome": "retryable", "retry_after_seconds": 30, "reason": "rate limited"}}` | `structuredContent: {"boss_step": {"outcome": "fatal", "reason": "card declined"}}` |
| Any tool or skill result | `{"boss_step": {"outcome": "retryable", "retry_after_seconds": 30, "reason": "…"}}` | `{"boss_step": {"outcome": "fatal", "reason": "…"}}` |
| Sandboxed command | print the `boss_step` JSON as the last line of output **and exit non-zero** | the same, with `"outcome": "fatal"` |
| Agent program | print the `boss_step` JSON (it becomes the program's `result`) **and exit non-zero** | the same |
| Python skill | `raise RetryableStepError("rate limited", retry_after=30)` | `raise FatalStepError("card declined")` |

(`RetryableStepError` and `FatalStepError` come from `boss_engine.services.step_attempt`.)

A command or program that exits 0 has succeeded, whatever it printed. Its output may include text
it was given, such as a ticket or a web page, and that text must not be able to stop or delay
the step. Only these exact forms count. Text like `fatal: not a git repository` is an ordinary failure, and
so is a result whose own `status` or `outcome` field says "retry". The step's run records what it
said under `step_signal`. The reason is passed through the same secret redaction as every step
output.

## Example: a payment step

The workflow step:

```json
{
  "id": "charge",
  "kind": "capability",
  "binding": {"custom_step": "charge_card",
              "inputs": {"amount": {"from_input": "amount"}, "card": {"from_input": "card"}}},
  "max_attempts": 4,
  "retry_backoff": {"initial_seconds": 10, "multiplier": 2, "max_seconds": 300},
  "on_error": "tell_the_customer"
}
```

The MCP tool behind `charge_card`, written in Python with the MCP SDK:

```python
@server.call_tool()
async def charge_card(name, arguments, ctx):
    meta = ctx.request_context.meta or {}
    key = meta.get("boss/idempotency_key")          # the same on every attempt
    reply = payments.post("/charges", json=arguments,
                          headers={"Idempotency-Key": key})
    if reply.status == 429:
        wait = int(reply.headers.get("Retry-After", "30"))
        return error(f"retryable(after={wait}): the payment provider is rate limiting")
    if reply.status == 402:
        return error(f"fatal({reply.json()['decline_reason']})")
    reply.raise_for_status()                         # anything else: retried on the policy
    return {"charge_id": reply.json()["id"]}
```

What happens:

1. Attempt 1 times out after the provider took the money. The step is retried.
2. Attempt 2 sends the same `Idempotency-Key`. The provider sees a charge it already made and
   returns it instead of charging again.
3. A 429 makes the step wait at least `Retry-After` seconds before its next attempt, even though
   its own back-off would have been 20 seconds.
4. A declined card ends the step at once. The run goes to `tell_the_customer`, with no further
   attempts that would only be declined again.
