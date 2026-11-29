"""CodexCodeAgent — the Codex CLI as a BUILD engine, held to the engine contract.

`GenericCliCodeAgent` drove `codex exec` as a black box: one prompt in, the final message out,
`turns=1`, no session, no transcript, no tokens. Every BOSS behaviour that reads more than that
(the warm fix round, the implement continuation, the test-budget trim, the install loop, the
build profile, the live transcript, the ledger) was either skipped or empty on Codex. This adapter
gives BOSS the same things it reads from Claude Code, from Codex's own interfaces:

  * SESSIONS. `codex exec --json` announces the session (`thread.started` -> `thread_id`) and
    `codex exec resume <id>` continues it, so a warm fix round on Codex is warm, as on Claude.
  * THE TRANSCRIPT. Every `item.completed` event becomes a turn in BOSS's common schema with
    BOSS's tool names (engine_contract): `command_execution` -> Bash call + result,
    `file_change` -> Write (add) / Edit (update, delete), `agent_message` -> completion,
    `web_search` -> WebSearch, `mcp_tool_call` -> the tool. Written AS IT HAPPENS, like Claude's.
  * USAGE. `turn.completed` carries input, cached-input, output and reasoning tokens; the ledger
    gets them in BOSS's split, stamped `billing: subscription` on a ChatGPT login (an API-key
    login is metered: usage_is_included reads the stamp, never the engine's name).
  * EFFORT. BOSS's per-stage effort maps onto Codex's `model_reasoning_effort`.
  * READ-ONLY. A reviewer runs with `--sandbox read-only`; a writer with `danger-full-access`
    inside BOSS's own sandbox (see the spec in cli_harness for why) — unless Setup found this
    login MANAGED by its organisation's Codex requirements (they can forbid full access, and
    Codex then silently falls back to read-only) and PROVED Codex's own workspace sandbox starts
    here, with the network and the toolchain caches it needs (engine_policy). Then, and only
    then, the writer runs `workspace-write`. A managed downgrade seen mid-session stops a writer
    with `policy_denied` (harness_failures), never "no test files".
  * THE DEADLINE. The stage's wall-time deadline bounds the process, as it bounds Claude's.

The prompt goes on stdin (`-`), which survives a prompt larger than one argv entry may be.
The event shapes follow `codex exec --json` (codex-cli 0.154): unknown events are ignored, never
fatal, and a stream that cannot be read still yields the final message from
`--output-last-message`, so a CLI version that changes its events loses the transcript, not the
build.
"""
from __future__ import annotations

from . import brief_items as _brief_items

import json
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import harness_failures, owned_process, review_tools
from .cli_harness import CliHarnessUnavailable, GenericCliCodeAgent, _proxy_scoped
from .engine_contract import EngineCapabilities
from .workspace_perms import tidies_workspace
from .harness_delivery import delivers_kit

_log = logging.getLogger(__name__)

#: BOSS effort level -> Codex `model_reasoning_effort` (low | medium | high | xhigh).
EFFORT_TO_CODEX = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh",
                   "max": "xhigh"}


class CodexStreamParser:
    """`codex exec --json` events, one line at a time, into BOSS's common turns."""

    def __init__(self) -> None:
        self.thread_id: Optional[str] = None
        self.usage: dict[str, Any] = {}
        self.final_message = ""
        self.error = ""
        #: The CLI's own diagnostics (`error` events and items), in order. Never the model's words.
        self.diagnostics: list[str] = []
        self.turns: list[dict[str, Any]] = []
        self.tool_calls = 0
        self.model_turns = 0
        self._index = 0

    def _add(self, row: dict[str, Any]) -> dict[str, Any]:
        row["turn_index"] = self._index
        self._index += 1
        self.turns.append(row)
        return row

    def feed(self, line: str) -> list[dict[str, Any]]:
        produced: list[dict[str, Any]] = []
        line = (line or "").strip()
        if not line.startswith("{"):
            return produced
        try:
            event = json.loads(line)
        except ValueError:
            return produced
        if not isinstance(event, dict):
            return produced
        kind = str(event.get("type") or "")
        if kind in ("thread.started", "session.created", "session_configured"):
            self.thread_id = str(event.get("thread_id") or event.get("session_id") or "") or None
        elif kind == "turn.started":
            self.model_turns += 1
        elif kind == "turn.completed":
            if isinstance(event.get("usage"), dict):
                # One turn per `codex exec`; a resumed session reports its own turn. Summed, in
                # case a CLI version reports more than one.
                for k, v in event["usage"].items():
                    if isinstance(v, (int, float)):
                        self.usage[k] = int(self.usage.get(k) or 0) + int(v)
        elif kind in ("turn.failed", "error"):
            err = event.get("error")
            self.error = str((err or {}).get("message") if isinstance(err, dict)
                             else (err or event.get("message") or ""))[:500]
            self.diagnostics.append(self.error)
        elif kind == "item.completed":
            item = event.get("item") or {}
            if isinstance(item, dict) and str(item.get("type") or "") == "error":
                # A NON-FATAL DIAGNOSTIC from the CLI itself (an org policy downgrading the
                # sandbox, an MCP server that did not start). Not a turn: the harness reads it
                # (harness_failures.check_stream), the transcript does not get an orphan row.
                self.diagnostics.append(str(item.get("message") or "")[:500])
            else:
                produced.extend(self._item(item))
        return produced

    def _item(self, item: dict[str, Any]) -> list[dict[str, Any]]:
        if not isinstance(item, dict):
            return []
        itype = str(item.get("type") or item.get("item_type") or "")
        out: list[dict[str, Any]] = []
        if itype in ("agent_message", "assistant_message"):
            text = str(item.get("text") or "")
            if text.strip():
                self.final_message = text
                out.append(self._add({"direction": "completion", "content": text}))
        elif itype == "command_execution":
            self.tool_calls += 1
            out.append(self._add({"direction": "tool_call", "tool_name": "Bash",
                                  "content": {"command": str(item.get("command") or "")}}))
            code = item.get("exit_code")
            out.append(self._add({
                "direction": "tool_result", "tool_name": "Bash",
                "content": str(item.get("aggregated_output") or item.get("output") or ""),
                "ok": (code in (0, None)) and str(item.get("status") or "") != "failed"}))
        elif itype == "file_change":
            for change in item.get("changes") or []:
                if not isinstance(change, dict):
                    continue
                self.tool_calls += 1
                tool = "Write" if str(change.get("kind") or "") == "add" else "Edit"
                out.append(self._add({"direction": "tool_call", "tool_name": tool,
                                      "content": {"file_path": str(change.get("path") or ""),
                                                  "kind": str(change.get("kind") or "")}}))
                out.append(self._add({"direction": "tool_result", "tool_name": tool,
                                      "content": str(change.get("kind") or "changed"),
                                      "ok": str(item.get("status") or "") != "failed"}))
        elif itype == "web_search":
            self.tool_calls += 1
            out.append(self._add({"direction": "tool_call", "tool_name": "WebSearch",
                                  "content": {"query": str(item.get("query") or "")}}))
        elif itype == "mcp_tool_call":
            self.tool_calls += 1
            name = f"mcp__{item.get('server') or '?'}__{item.get('tool') or '?'}"
            out.append(self._add({"direction": "tool_call", "tool_name": name,
                                  "content": item.get("arguments") or {}}))
            out.append(self._add({"direction": "tool_result", "tool_name": name,
                                  "content": str(item.get("result") or item.get("error") or ""),
                                  "ok": str(item.get("status") or "") != "failed"}))
        return out


class CodexCodeAgent(GenericCliCodeAgent):
    """`codex exec` with sessions, a transcript, usage and effort (see the module docstring)."""

    # `read_only_shell`: Codex's own read-only sandbox needs user namespaces a container does
    # not grant (`bwrap: No permissions to create a new namespace`, BOSSAPP-1350), so every
    # command a reviewer tried failed and it judged blind. Review seats run on a throwaway copy
    # with no inner sandbox, as write mode already does, and BOSS holds read-only itself
    # (engine_contract + readonly_guard).
    capabilities = EngineCapabilities(resume=True, read_only=True, read_only_shell=True,
                                      effort=True, reports_cost=True, streams_turns=True,
                                      budget_limit=True)

    def _usage(self, parser: CodexStreamParser, model: str, *,
               metered: bool) -> tuple[dict[str, Any], int]:
        """Codex's numbers in BOSS's split, as the Codex chat adapter maps them."""
        from .included_spend import BILLING_METERED, BILLING_SUBSCRIPTION
        from .openai_adapter import list_price_cost_usd_micros

        u = parser.usage
        cache_read = int(u.get("cached_input_tokens") or 0)
        cache_write = int(u.get("cache_write_input_tokens") or 0)
        prompt = max(int(u.get("input_tokens") or 0) - cache_read, 0)
        completion = int(u.get("output_tokens") or 0) + int(u.get("reasoning_output_tokens") or 0)
        usage = {
            "model": model or (getattr(self.settings, "codex_cli_model", "") or "") or "codex-cli",
            "prompt_tokens": prompt, "completion_tokens": completion,
            "cache_read_tokens": cache_read, "cache_write_tokens": cache_write,
            "total_tokens": prompt + cache_read + cache_write + completion,
            # A ChatGPT login is a subscription; an API key in the child's environment is money.
            "billing": BILLING_METERED if metered else BILLING_SUBSCRIPTION,
        }
        # BOSSAPP-782: list-price value of Codex tokens, consistent with Claude CLI token pricing.
        cost, _ = list_price_cost_usd_micros(usage)
        usage["cost_usd_micros"] = int(cost)
        return usage, int(cost)

    def _codex_argv(self, *, read_only: bool, model: Optional[str], resume: Optional[str],
                    final_path: str, by_copy: bool = False,
                    env: Optional[dict] = None) -> list[str]:
        from .code_agent import _current_effort

        binary = self._resolve_binary()
        common = ["--skip-git-repo-check", "--json", "--output-last-message", final_path]
        from .model_router.compat import fits

        if model and fits("codex", model):
            common += ["--model", model]
        elif model:
            # THE LAST LINE (model_router.compat): a Claude/Gemini name never reaches codex.
            _log.warning("codex cannot run model %s; using its own default", model)
        effort = EFFORT_TO_CODEX.get(str(_current_effort() or "").lower())
        if effort:
            common += ["-c", f'model_reasoning_effort="{effort}"']
        # A reviewer on BOSS's throwaway copy runs unsandboxed, as the writer does: the copy and
        # readonly_guard are the boundary, Codex's own cannot start in a container. A login
        # whose organisation forbids full access, with Codex's own sandbox PROVED at Setup,
        # writes (and reviews a copy) in `workspace-write` instead (engine_policy).
        from .engine_policy import codex_writer_mode, setup_sentence, workload_env

        # The roots are the WORKLOAD's: under a build's sandbox identity its own HOME.
        policy = self._policy()
        if (not read_only or by_copy) and policy.get("state") == "cannot_write":
            # BOSS RE-CHECKS ITSELF FIRST (BOSSAPP-1441): a person used to press Re-check in
            # Setup › Models; the same governed check now runs here, once per login per window.
            from .engine_policy import recheck_before_refusing

            policy = recheck_before_refusing(
                getattr(self, "settings", None),
                getattr(getattr(self, "spec", None), "entitlement_source_id", None),
                "codex") or policy
            self.engine_policy = policy
        if (not read_only or by_copy) and policy.get("state") == "cannot_write":
            raise harness_failures.HarnessFailure(harness_failures.HarnessVerdict(
                engine="codex", kind="policy_denied", where="preflight",
                message="engine_write_unavailable: the recorded engine check cannot write here",
                fix=(setup_sentence("codex", policy) or "Restore the engine's write capability").rstrip(". ")
                    + "; BOSS re-checked Codex itself and it still cannot write here"))
        writer = codex_writer_mode(policy, workload_env(env) if env is not None else None)
        if read_only and not by_copy:
            mode, extra = "read-only", []
        else:
            mode, extra = writer["mode"], list(writer["config"])
        if resume:
            # `exec resume` takes no --sandbox flag; the same policy goes in as config.
            return [binary, "exec", "resume", *common, "-c", f'sandbox_mode="{mode}"', *extra,
                    resume, "-"]
        return [binary, "exec", "--color", "never", "--sandbox", mode, *extra, *common, "-"]

    def _policy(self) -> dict[str, Any]:
        """What Setup recorded for this login's organisation policy (engine_policy), or {}."""
        held = getattr(self, "engine_policy", None)
        if isinstance(held, dict):
            return held
        from .engine_policy import recorded

        return recorded(self.spec.entitlement_source_id or self.engine)

    @tidies_workspace
    @_proxy_scoped
    @delivers_kit
    def run_role(self, prompt: str, cwd: Path, *, read_only: bool = False,
                 model: Optional[str] = None, resume_session_id: Optional[str] = None,
                 max_turns: Optional[int] = None, parallel_agents: int = 0,
                 max_budget_usd: Optional[float] = None,
                 on_turn: Optional[Callable[[dict], None]] = None, **_ignored: Any) -> dict:
        from .code_agent import _cap_to_deadline, _drain, register_seat, release_seat
        from .llm_telemetry import record_agent_turns, record_llm_call
        from .scheduling import low_priority

        # The same checks as every CLI session (a tripped harness, read-only, the login).
        self._preflight(read_only=read_only,
                        read_only_by_copy=bool(_ignored.get("_contract_read_only_copy")))
        from .claude_credential import split_pick

        # The job's credential choice ("sub:"/"key:" on its model): _env applies it, the CLI
        # gets the bare model name.
        self._pick, model = split_pick(model)
        model = self._versioned_model(model)   # BOSSAPP-858: release window / model fallback
        # ONE environment per session: each `_env()` issues a model-proxy run token, and the
        # billing stamp reads the same env the child ran with. An API key reaches the child
        # only as a run token (model_proxy), so its presence is what says "metered".
        env = self._env()
        metered = bool((env.get("OPENAI_API_KEY") or "").strip())
        timeout = _cap_to_deadline(
            int(self.spec.review_timeout if read_only else self.spec.timeout), read_only=read_only)
        fd, final_path = tempfile.mkstemp(prefix="boss-codex-final-", suffix=".txt")
        os.close(fd)
        resume = None if read_only else resume_session_id
        started = time.monotonic()
        parser = CodexStreamParser()
        written = {"rows": 0}
        try:
            record_agent_turns([], engine_name=self.engine, model=model or "", prompt=prompt)
        except Exception:  # noqa: BLE001 — a transcript never fails a build
            pass

        # A session that must write: a review seat on a copy runs in writer mode but is not one.
        writer = not read_only
        budget_micros = (int(round(max(float(max_budget_usd), 0.01) * 1_000_000))
                         if max_budget_usd is not None else None)
        budget_hit = {"hit": False}
        active_child: list[Any] = [None]

        def _on_line(line: str) -> None:
            seen = len(parser.diagnostics)
            produced = parser.feed(line)
            if len(parser.diagnostics) > seen:
                # The CLI's own diagnostic (an `error` event or item): its sandbox could not
                # start, or its organisation's requirements took the writer's access away. Read
                # as the CLI's stream — never as a refused login (an MCP server's 401 is not).
                harness_failures.check_stream(line, engine=self.engine, writer=writer)
            if metered and budget_micros is not None and not budget_hit["hit"]:
                _, running_cost = self._usage(parser, model or "", metered=metered)
                if running_cost >= budget_micros:
                    budget_hit["hit"] = True
                    child = active_child[0]
                    if child is not None and child.poll() is None:
                        try:
                            child.terminate()
                        except OSError:
                            pass
            if not produced:
                return
            try:
                written["rows"] += int(record_agent_turns(produced, engine_name=self.engine,
                                                          model=model or "") or 0)
            except Exception:  # noqa: BLE001
                pass
            # THE ONE SHARED TURN PATH (harness_failures.deliver_turns): a bwrap line in place of
            # a command's output stops the session at its first occurrence.
            harness_failures.deliver_turns(produced, on_turn, engine=self.engine, writer=writer)

        def _on_err_line(line: str) -> None:
            # Codex logs its requirements downgrade to stderr as well as the stream.
            harness_failures.check_stream(line, engine=self.engine, writer=writer)

        def _attempt(resume_id: Optional[str],
                     text: Optional[str] = None) -> subprocess.CompletedProcess:
            argv = self._codex_argv(read_only=read_only, model=model, resume=resume_id,
                                    final_path=final_path,
                                    by_copy=bool(_ignored.get("_contract_read_only_copy")),
                                    env=env)
            if "workspace-write" in argv or 'sandbox_mode="workspace-write"' in argv:
                # Codex makes a writable root writable only when it exists (measured, 0.158).
                from .engine_policy import prepare_cache_roots

                prepare_cache_roots(env)
            child = owned_process.popen(
                low_priority(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, cwd=str(cwd), env=env)
            active_child[0] = child
            register_seat(child.pid, "review" if read_only else "agent")
            from . import start_profile

            start_profile.engine_started()
            try:
                if child.stdin is not None:
                    try:
                        child.stdin.write(prompt if text is None else text)
                    finally:
                        child.stdin.close()
                out, err = _drain(child, timeout=timeout, on_line=_on_line,
                                  on_err_line=_on_err_line)
            finally:
                active_child[0] = None
                release_seat(child.pid)
            return subprocess.CompletedProcess(argv, child.returncode, out, err)

        try:
            proc = _attempt(resume)
            if not budget_hit["hit"] and proc.returncode != 0 and resume and not parser.final_message:
                # A session Codex no longer has (another machine, a cleaned home) is continued
                # as a new one: BOSS never fails a fix round on a lost session.
                from .engine_contract import LEDGER, seeded_prompt

                _log.info("codex could not resume %s; starting a new session", resume)
                # Seeded with what the lost session was asked and reported, as BOSS does for
                # an engine with no sessions at all (engine_contract.seeded_prompt).
                seeded = seeded_prompt(prompt, LEDGER.get(resume))
                resume = None
                proc = _attempt(None, seeded)
            if not budget_hit["hit"] and proc.returncode != 0 and not parser.final_message:
                from .cli_harness import _looks_like_revoked_credential

                if _looks_like_revoked_credential(proc.stdout, proc.stderr):
                    restored = self._authorise_from_file(cli_reports_signed_in=False)
                    if restored.get("authorised"):
                        proc = _attempt(resume)
        except harness_failures.HarnessFailure:
            _unlink(final_path)
            raise
        except subprocess.TimeoutExpired:
            record_llm_call(engine_name=self.engine, usage={"model": model or ""},
                            latency_ms=int((time.monotonic() - started) * 1000),
                            ok=False, error=f"timed out after {timeout}s",
                            billing="metered" if metered else "subscription")
            _unlink(final_path)
            raise CliHarnessUnavailable(f"codex did not finish within {timeout}s") from None
        except FileNotFoundError as exc:
            _unlink(final_path)
            raise CliHarnessUnavailable(f"codex is not installed: {exc}") from None
        summary = ""
        try:
            summary = Path(final_path).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
        _unlink(final_path)
        summary = summary or parser.final_message.strip()
        stop_reason = "budget_cap" if budget_hit["hit"] else "done"
        if stop_reason == "budget_cap":
            from .engine_contract import BUDGET_PARTIAL_MARKER

            summary = (summary + "\n" if summary else "") + BUDGET_PARTIAL_MARKER
        ok = (proc.returncode == 0) or stop_reason == "budget_cap"
        if ok and stop_reason != "budget_cap":
            self.remember_rotated_credential()
        if written["rows"] == 0 and parser.turns:
            try:
                record_agent_turns(parser.turns, engine_name=self.engine, model=model or "")
            except Exception:  # noqa: BLE001
                pass
        usage, cost = self._usage(parser, model or "", metered=metered)
        ms = int((time.monotonic() - started) * 1000)
        record_llm_call(engine_name=self.engine, usage=usage, cost_usd_micros=cost,
                        latency_ms=ms, turns=max(1, parser.model_turns), ok=ok,
                        error=None if ok else (parser.error or (proc.stderr or ""))[:400])
        if stop_reason != "budget_cap":
            self._raise_harness_verdict(stdout=proc.stdout or "", stderr=proc.stderr or "",
                                        summary=summary, ok=ok, writer=writer)
        if not ok:
            # The CLI's stderr can quote a credential back on an auth failure: only the status
            # and the event stream's own error travel.
            detail = parser.error or (proc.stdout or "")[-300:]
            raise CliHarnessUnavailable(f"codex exited {proc.returncode}: {detail[:300]}")
        out_res: dict[str, Any] = {
            "summary": _brief_items.clip_summary(summary) or "(codex produced no summary)",
            "usage": usage,
            "cost_usd_micros": cost,
            "cost_unreported": False,
            "turns": max(1, parser.model_turns),
            "tool_calls": parser.tool_calls,
            "model": model or "",
            "session_id": parser.thread_id or resume,
            # Whether this session continued the one it was asked to: a read-only seat never
            # does, and a session Codex lost was started anew (engine_contract).
            "resumed": bool(resume),
            "stop_reason": stop_reason,
            "exit_code": proc.returncode,
            # The CLI's own diagnostics (a managed policy's downgrade on a review seat, which
            # does not stop it): Setup's engine check reads these.
            **({"diagnostics": parser.diagnostics[:20]} if parser.diagnostics else {}),
            # What the CLI itself printed for its tools (never the model's words): a seat whose
            # commands could not run is NOT RUN (review_tools).
            **({"tools_blocked": blocked} if (blocked := review_tools.blocked_by_transport(
                proc.stderr, proc.stdout)) else {}),
        }
        if stop_reason == "budget_cap" and max_budget_usd is not None:
            out_res["budget_ceiling_usd"] = float(max_budget_usd)
        return out_res


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
