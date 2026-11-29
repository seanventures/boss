"""A custom step knows which attempt it is, and can say "later" or "never" (BOSSAPP-1520).

THE GAP. BOSS's own side effects carry stable keys and side-effect classes (kernel/idempotency.py,
durable_operations.py); a customer's custom step got nothing. Its MCP tool could not tell attempt
1 from attempt 3, so a payment step retried after a timeout charged twice unless its author
invented a key, and a "declined card" was retried like a network blip.

THE CONTRACT (ONE_RUN_ENGINE.md §3.2, §3.9; services/step_attempt.py):
* every attempt is told run_id, step_id, iteration, attempt, max_attempts and
  an idempotency key — an opaque HMAC of run_id:step_id:iteration, the SAME on every attempt —
  as MCP `_meta`, as an Idempotency-Key header, and as BOSS_* env vars; BOSS's run and step ids
  reach an MCP server only where its headers policy forwards run metadata (`forward: [run_id]`);
* `retryable(after=N)` is not claimed again before N; `fatal(reason)` spends no retries;
* nothing secret is ever in what the step is told.
"""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from boss_engine.services import agents
from boss_engine.services import run_secret_redaction
from boss_engine.services import step_attempt as sa
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services import workflows
from boss_engine.services.mcp_client import MCPClient, _tool_error

from .test_an_mcp_step_runs_only_as_an_agent_holding_its_server import (  # noqa: F401
    TOOL, _Ctx, _mcp_step, _server, eng, project)
from .test_workflow_capability_runner import RecordingRegistry, RecordingTool

from boss_engine.services import mcp_headers_policy as hp

ALWAYS_META = {"boss/attempt", "boss/max_attempts", "boss/idempotency_key"}
ID_META = {"boss/run_id", "boss/step_id", "boss/iteration"}


def MCPToolError(said: str):
    """What MCPClient.call_tool raises for a tool that answered `isError` with these words."""
    return _tool_error({"isError": True}, [said])


@pytest.fixture()
def tool(monkeypatch):
    """The MCP server's side of every call: what it was told, and what it answers next."""
    seen: list[dict] = []
    answers: list = []

    def call_tool(self, url, name, args, headers=None, call_headers=None, meta=None):
        seen.append({"args": dict(args), "headers": dict(headers or {}),
                     "call_headers": dict(call_headers or {}), "meta": dict(meta or {})})
        answer = answers.pop(0) if answers else {"ok": True}
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(MCPClient, "list_tools", lambda self, url, headers=None: [
        {"name": TOOL, "inputSchema": {"type": "object"}}])
    monkeypatch.setattr(MCPClient, "call_tool", call_tool)
    # The error path's step (`cost_check`) reads costs; nothing else is offered.
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry(
        [RecordingTool("get_costs", {"spend_usd": 0})]))
    return seen, answers


def _run(c, project, *, max_attempts=3, on_error=False, text_in="pay 10 EUR", policy=None):
    sid = _server(c, project)
    if policy is not None:
        c.execute(text("UPDATE mcp_servers SET headers_policy = CAST(:h AS JSONB) WHERE id=:i"),
                  {"h": json.dumps(hp.validate(policy)), "i": sid})
    agents.grant_mcp(c, project, actor="op", role_key="publisher", mcp_server_id=sid)
    _mcp_step(c, project, sid, key="charge_card")
    steps = [{"id": "charge", "kind": "capability", "next": [], "approval": {"mode": "auto"},
              "max_attempts": max_attempts,
              **({"on_error": "refund"} if on_error else {}),
              "binding": {"custom_step": "charge_card", "inputs": {"text": text_in}}}]
    if on_error:
        steps.append({"id": "refund", "kind": "capability", "approval": {"mode": "auto"},
                      "binding": {"capability": "cost_check", "inputs": {}}})
    key = f"pay_{uuid.uuid4().hex[:6]}"
    definition = workflows.create_definition(
        c, project_id=project, workflow_key=key, name=key, description=None, actor="op",
        namespace="product")
    version = workflows.publish_version(c, project_id=project, definition_id=definition["id"],
                                        actor="op",
                                        spec={"entry_step": "charge", "steps": steps})
    return workflows.start_run(c, project_id=project, actor="op", input_data={},
                               dedupe_key=f"dk_{uuid.uuid4().hex[:10]}",
                               workflow_version_id=version["id"])


def _step(c, run_id, step_id="charge"):
    return c.execute(text("SELECT * FROM workflow_step_runs WHERE workflow_run_id=:r AND "
                          "step_id=:s ORDER BY created_at DESC LIMIT 1"),
                     {"r": run_id, "s": step_id}).mappings().one()


def _make_due(c, run_id):
    """The clock moving on: the retry's run_after is now in the past."""
    c.execute(text("UPDATE workflow_step_runs SET run_after = now() - interval '1 second' "
                   "WHERE workflow_run_id=:r AND status='ready'"), {"r": run_id})


def test_a_step_failing_twice_is_told_the_same_key_on_all_three_attempts(eng, project, tool):
    seen, answers = tool
    answers.extend([MCPToolError("the gateway timed out"), MCPToolError("still down"),
                    {"charged": True}])
    with eng.begin() as c:
        run = _run(c, project, policy={"forward": ["run_id"]})
        for _ in range(6):
            runner.tick(c, _Ctx(eng), project_id=project)
            if _step(c, run["id"])["status"] == "succeeded":
                break
            _make_due(c, run["id"])
        row = _step(c, run["id"])
    assert row["status"] == "succeeded", dict(row)
    assert len(seen) == 3, seen
    want = sa.StepAttempt(run["id"], "charge", 0).idempotency_key
    assert want.startswith("bsk_") and run["id"] not in want
    assert [call["meta"]["boss/idempotency_key"] for call in seen] == [want] * 3
    assert [call["meta"]["boss/attempt"] for call in seen] == [1, 2, 3]
    assert {call["meta"]["boss/max_attempts"] for call in seen} == {3}
    assert {call["meta"]["boss/run_id"] for call in seen} == {run["id"]}
    assert {call["meta"]["boss/step_id"] for call in seen} == {"charge"}
    # The same facts as headers, for a tool that reads HTTP rather than `_meta` — the ids
    # because this server's policy forwards run metadata.
    assert [call["call_headers"]["Idempotency-Key"] for call in seen] == [want] * 3
    assert [call["call_headers"]["X-BOSS-Attempt"] for call in seen] == ["1", "2", "3"]
    assert {call["call_headers"]["X-BOSS-Step-Id"] for call in seen} == {"charge"}
    # The tool's own arguments are untouched: the attempt is metadata, never an input.
    assert all(call["args"] == {"text": "pay 10 EUR"} for call in seen)


def test_retryable_after_n_is_not_claimed_again_before_n(eng, project, tool):
    seen, answers = tool
    answers.extend([MCPToolError("retryable(after=120): the provider is rate limiting"),
                    {"charged": True}])
    with eng.begin() as c:
        run = _run(c, project)
        runner.tick(c, _Ctx(eng), project_id=project)
        row = _step(c, run["id"])
        assert row["status"] == "ready", dict(row)
        wait = c.execute(text("SELECT EXTRACT(EPOCH FROM (run_after - now())) FROM "
                              "workflow_step_runs WHERE id=:i"), {"i": row["id"]}).scalar()
        assert 110 <= float(wait) <= 121, wait
        assert row["output"]["step_signal"] == {"outcome": "retryable", "retry_after_seconds": 120,
                                                "reason": "the provider is rate limiting"}
        assert "retried in 120s" in row["last_error"]
        # Ticks before N: nothing is claimed, nothing is called.
        runner.tick(c, _Ctx(eng), project_id=project)
        runner.tick(c, _Ctx(eng), project_id=project)
        assert len(seen) == 1
        assert _step(c, run["id"])["attempt"] == 1
        _make_due(c, run["id"])
        runner.tick(c, _Ctx(eng), project_id=project)
        row = _step(c, run["id"])
    assert row["status"] == "succeeded", dict(row)
    assert [call["meta"]["boss/attempt"] for call in seen] == [1, 2]


def test_retry_after_never_shortens_the_steps_own_backoff():
    """`_fail_attempt` takes the LATER of the two; the step's back-off is a floor."""
    step = {"retry_backoff": {"initial_seconds": 60, "multiplier": 2, "max_seconds": 600}}
    assert max(5, workflows.retry_backoff_seconds(step, 1)) == 60
    assert max(300, workflows.retry_backoff_seconds(step, 1)) == 300


@pytest.mark.parametrize("answer", [
    MCPToolError("fatal(card declined)"),
    {"boss_step": {"outcome": "fatal", "reason": "card declined"}},
])
def test_fatal_spends_no_retries_and_takes_the_error_path(eng, project, tool, answer):
    seen, answers = tool
    answers.append(answer)
    with eng.begin() as c:
        run = _run(c, project, max_attempts=5, on_error=True)
        runner.tick(c, _Ctx(eng), project_id=project)
        row = _step(c, run["id"])
        assert row["status"] == "failed", dict(row)
        assert row["attempt"] == 1
        assert row["output"]["error_path_taken"] == "refund"
        assert row["output"]["step_signal"]["outcome"] == "fatal"
        assert "card declined" in row["last_error"] and "not retried" in row["last_error"]
        runner.tick(c, _Ctx(eng), project_id=project)
        assert _step(c, run["id"], "refund")["status"] == "succeeded"
    assert len(seen) == 1


def test_fatal_without_an_error_path_is_dead_lettered_at_once(eng, project, tool):
    seen, answers = tool
    answers.append(MCPToolError("fatal(card declined)"))
    with eng.begin() as c:
        run = _run(c, project, max_attempts=5)
        runner.tick(c, _Ctx(eng), project_id=project)
        row = _step(c, run["id"])
        letters = c.execute(text("SELECT count(*) FROM deadletters WHERE source_id=:i"),
                            {"i": row["id"]}).scalar()
    assert row["status"] == "deadlettered" and letters == 1
    assert len(seen) == 1


def test_a_returned_retryable_result_is_a_failed_attempt_too(eng, project, tool):
    """The success-shaped road: a tool that answers `{"boss_step": …}` rather than erroring."""
    seen, answers = tool
    answers.extend([sa.retryable(after=45, reason="settlement window closed"), {"ok": 1}])
    with eng.begin() as c:
        run = _run(c, project)
        runner.tick(c, _Ctx(eng), project_id=project)
        row = _step(c, run["id"])
    assert row["status"] == "ready" and row["output"]["step_signal"]["retry_after_seconds"] == 45
    assert len(seen) == 1


def test_a_server_that_forwards_nothing_gets_only_the_opaque_key(eng, project, tool):
    """`allow: []` and no `forward`: no BOSS id in a header or in `_meta` — only the
    Idempotency-Key, which names nothing, and the attempt counters."""
    seen, answers = tool
    with eng.begin() as c:
        run = _run(c, project, policy={"allow": []})
        runner.tick(c, _Ctx(eng), project_id=project)
    call = seen[0]
    assert set(call["meta"]) == ALWAYS_META, call["meta"]
    assert set(call["call_headers"]) == {"Idempotency-Key"}, call["call_headers"]
    told = json.dumps({"meta": call["meta"], "headers": call["call_headers"]})
    assert run["id"] not in told and "charge" not in told
    assert call["call_headers"]["Idempotency-Key"] == call["meta"]["boss/idempotency_key"]


def test_a_server_with_no_policy_gets_no_ids_either(eng, project, tool):
    seen, _ = tool
    with eng.begin() as c:
        run = _run(c, project)
        runner.tick(c, _Ctx(eng), project_id=project)
    assert set(seen[0]["meta"]) == ALWAYS_META
    assert run["id"] not in json.dumps(seen[0])


def test_secrets_are_never_in_what_the_step_is_told(eng, project, tool):
    seen, answers = tool
    secret = f"sk-live-{uuid.uuid4().hex}"
    run_secret_redaction.register(secret, run_id=f"other-{uuid.uuid4().hex[:6]}")
    answers.append(MCPToolError(f"retryable(after=10): bad token {secret}"))
    with eng.begin() as c:
        run = _run(c, project, text_in=f"card {secret}", policy={"forward": ["run_id"]})
        runner.tick(c, _Ctx(eng), project_id=project)
        row = _step(c, run["id"])
    call = seen[0]
    assert set(call["meta"]) == ALWAYS_META | ID_META
    told = json.dumps({"meta": call["meta"], "headers": call["call_headers"]})
    assert secret not in told
    # Ids and counters only: nothing an input or a credential could reach.
    assert all(isinstance(v, int) or v in (run["id"], "charge")
               or (isinstance(v, str) and v.startswith("bsk_"))
               for v in call["meta"].values()), call["meta"]
    assert {"Idempotency-Key", "X-BOSS-Step-Id", "X-BOSS-Attempt"} <= set(call["call_headers"])
    # The tool's reason is scrubbed before it is kept.
    assert secret not in (row["last_error"] or "")
    assert secret not in json.dumps(row["output"], default=str)


# ── the contract itself ─────────────────────────────────────────────────────────────────────


def test_the_key_names_the_work_not_the_attempt():
    first = sa.StepAttempt("wfr_1", "charge", iteration=0, attempt=1, max_attempts=3)
    third = sa.StepAttempt("wfr_1", "charge", iteration=0, attempt=3, max_attempts=3)
    item = sa.StepAttempt("wfr_1", "charge", iteration=1, attempt=1, max_attempts=3)
    key = first.idempotency_key
    assert key == third.idempotency_key and first.work_id == "wfr_1:charge:0"
    assert item.idempotency_key != key
    # Opaque: no run or step id in it, the same in every process (keyed by the install).
    assert key.startswith("bsk_") and "wfr_1" not in key and "charge" not in key
    assert key == sa.opaque_key("wfr_1:charge:0")
    assert third.env() == {"BOSS_RUN_ID": "wfr_1", "BOSS_STEP_ID": "charge",
                           "BOSS_ITERATION": "0", "BOSS_ATTEMPT": "3",
                           "BOSS_MAX_ATTEMPTS": "3", "BOSS_IDEMPOTENCY_KEY": key}
    assert third.headers() == {"Idempotency-Key": key}
    assert set(third.headers(forward_ids=True)) == {"Idempotency-Key", "X-BOSS-Run-Id",
                                                    "X-BOSS-Step-Id", "X-BOSS-Attempt"}
    assert sa.from_context("", {"id": "s"}, {}) is None
    assert sa.from_context("wfr_1", {"id": "s"}, {"step_attempt": 2, "step_iteration": 4,
                                                  "step_max_attempts": 5}) == \
        sa.StepAttempt("wfr_1", "s", 4, 2, 5)


@pytest.mark.parametrize("said, outcome, after, reason", [
    ("retryable(after=30): rate limited", "retryable", 30, "rate limited"),
    ("RETRYABLE(after=5s)", "retryable", 5, ""),
    ("retryable(after=99999999): x", "retryable", sa.MAX_RETRY_AFTER_SECONDS, "x"),
    ("fatal(card declined (code 51))", "fatal", 0, "card declined (code 51)"),
    ("fatal(): no such account", "fatal", 0, "no such account"),
])
def test_the_text_convention(said, outcome, after, reason):
    signal = sa.from_text(said)
    assert signal == sa.StepSignal(outcome, reason, after)
    assert sa.from_text(signal.render()) == signal


@pytest.mark.parametrize("said", ["fatal: not a git repository", "the call is retryable later",
                                  "", None])
def test_ordinary_words_are_not_a_signal(said):
    assert sa.from_text(said) is None


def test_a_signal_is_found_where_each_kind_of_step_returns_it():
    retry = {"boss_step": {"outcome": "retryable", "retry_after_seconds": 7}}
    assert sa.from_output(retry).retry_after_seconds == 7                       # tool / builtin
    assert sa.from_output({"result": retry, "exit_code": 3}).outcome == "retryable"  # program
    printed = "charging...\n" + json.dumps(sa.fatal("card declined")) + "\n"
    assert sa.from_output({"exit_code": 1, "log_tail": printed}).reason == "card declined"


@pytest.mark.parametrize("code", [0, None, True])
def test_printed_text_is_never_a_signal_when_the_command_succeeded(code):
    """A command that echoes text it was given (a ticket, a page) cannot stop or delay its own
    step by printing a `boss_step` line: printed output counts only with a non-zero exit."""
    printed = "echo:\n" + json.dumps(sa.fatal("injected")) + "\n"
    assert sa.from_output({"exit_code": code, "log_tail": printed}) is None
    assert sa.from_output({"exit_code": code, "stdout": printed,
                           "result": sa.retryable(9999)}) is None
    assert sa.from_output({"status": "fatal", "outcome": "retryable"}) is None  # not namespaced
    assert sa.from_output({"boss_step": {"outcome": "maybe"}}) is None


def test_a_python_skill_raises_it_and_the_runtime_does_not_retry_on_the_spot():
    error = sa.RetryableStepError("busy", retry_after=20)
    assert error.retryable is False and sa.from_text(str(error)) == sa.StepSignal(
        "retryable", "busy", 20)
    assert sa.FatalStepError("declined").retryable is False
    assert sa.from_text(str(sa.FatalStepError("declined"))).outcome == "fatal"


def test_an_mcp_tool_error_with_structured_content_keeps_its_signal():
    error = _tool_error({"isError": True, "structuredContent": sa.retryable(15, "later")},
                        ["provider busy"])
    assert sa.from_text(str(error)) == sa.StepSignal("retryable", "later", 15)
    assert error.retryable is False
    plain = _tool_error({"isError": True}, ["provider busy"])
    assert str(plain) == "provider busy" and getattr(plain, "retryable", True) is True


def test_a_command_and_a_program_get_the_attempt_as_environment(monkeypatch):
    """The container road: `--env BOSS_*` on the exec, and a secret-shaped name never."""
    from boss_engine.services import container_runner as cr

    ran: list[list[str]] = []

    class _Done:
        returncode, stdout, stderr = 0, "", ""

    runner_ = cr.ContainerCommandRunner.__new__(cr.ContainerCommandRunner)
    runner_.binary, runner_.container_id = "docker", "cid"
    monkeypatch.setattr(cr.ContainerCommandRunner, "start", lambda self: None)
    monkeypatch.setattr(cr.owned_process, "boss_run",
                        lambda argv, **kw: ran.append(list(argv)) or _Done())
    attempt = sa.StepAttempt("wfr_1", "charge", 0, 2, 3)
    runner_.run("python3 program.py", timeout=5,
                env={**attempt.env(), "PAYMENTS_API_KEY": "nope"})
    argv = ran[0]
    pairs = [argv[i + 1] for i, part in enumerate(argv) if part == "--env"]
    assert f"BOSS_IDEMPOTENCY_KEY={attempt.idempotency_key}" in pairs and "BOSS_ATTEMPT=2" in pairs
    assert not any(p.startswith("PAYMENTS_API_KEY") for p in pairs)

    from boss_engine.services.skill_executors import SkillExecutorContext, _attempt_env

    plain = SkillExecutorContext(settings=None, connection=None, project_id="p", actor="a")
    assert _attempt_env(plain) == {} and plain.attempt_headers() == {}
    stepped = SkillExecutorContext(settings=None, connection=None, project_id="p", actor="a",
                                   step_attempt=attempt)
    assert _attempt_env(stepped) == {"env": attempt.env()}
    # A built-in's third-party call gets the opaque key and nothing that names BOSS's ids.
    assert stepped.attempt_headers() == {"Idempotency-Key": attempt.idempotency_key}
