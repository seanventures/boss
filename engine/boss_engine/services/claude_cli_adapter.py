"""ClaudeCliAdapter — use the Claude Code CLI (`claude -p`) as a raw completion
backend so BOSS can drive its OWN governed tool-calling loop while the actual
inference runs on a Claude Max subscription instead of a paid API.

`claude -p` does not expose native function-calling for *our* tool schemas (it
only tool-uses Claude Code's own tools), so we emulate it: render the
conversation + our tool schemas into a prompt, instruct Claude to reply with a
single JSON object describing the next tool call (or a final answer), shell out
to `claude -p --output-format json`, and parse the JSON back into the exact
`(message, usage)` shape the OpenAI adapter returns. The rest of BOSS's loop is
unchanged.

Note: a consumer Max subscription is licensed for interactive use; running it as
an automated backend is a prototype/dogfooding convenience, not a production
inference path.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional, Tuple

from ..config import Settings
from . import owned_process
from .included_spend import BILLING_SUBSCRIPTION
from . import protocol_reply
from .scheduling import low_priority

_log = logging.getLogger(__name__)


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    # remove ```json ... ``` or ``` ... ``` wrappers
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z0-9]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def _unwrapped_final(text: str) -> str:
    """A tool-less reply that came back in the tool protocol's JSON, as the plain answer.

    The protocol object is read at the TOP of the text (protocol_reply.parse), never as the first
    balanced object inside it: a malformed reply's nested `arguments` object used to be taken
    for the whole reply, and the raw protocol JSON reached the person. Other JSON is left alone.
    """
    obj = protocol_reply.parse(text)
    if not obj or not (protocol_reply.PROTOCOL_KEYS & set(obj)):
        return text
    return protocol_reply.prose_of_final(obj) or str(obj.get("thought") or "").strip() or text


#: The marker agent_steps.OUTCOME_ASK puts in an agent step's ask, and the line that lists
#: the fields the step asked for (agent_steps.run). Only a conversation carrying the marker asked
#: for a structured answer.
_STRUCTURED_MARK = "WHEN YOU HAVE FINISHED, end your reply with a JSON object"
_ALSO_KEYS = re.compile(r"also include these keys:\n((?:  [A-Za-z_][A-Za-z0-9_]*\n?)+)")
_OUTCOME_KEYS = ("outcome", "reason", "needs")


def asked_fields(messages: list[dict]) -> frozenset:
    """The answer fields this conversation ASKED for: the agent step's outcome keys and the
    fields it named (``produces``) — empty for every other caller (chat, deciders, plans)."""
    for m in messages or ():
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        text = m.get("content") if isinstance(m.get("content"), str) else ""
        if _STRUCTURED_MARK not in text:
            continue
        named = set(_OUTCOME_KEYS)
        for block in _ALSO_KEYS.findall(text):
            named |= {ln.strip() for ln in block.splitlines() if ln.strip()}
        return frozenset(named)
    return frozenset()


def _with_answer_fields(final: str, obj: dict, asked: frozenset = frozenset()) -> str:
    """THE STRUCTURED ANSWER SURVIVES THE PROTOCOL — FOR A CALLER THAT ASKED FOR ONE (Operation
    Vigil acceptance, 2026-12-12).

    An agent step asks its agent to end with ONE JSON object: its outcome and the fields the step
    needs (agent_steps.OUTCOME_ASK, ``produces``). On a CLI brain the model answers inside the
    tool protocol and puts those keys BESIDE "thought" and "final"; only "final" was kept, so every
    declared outcome and asked-for field was lost (every Vigil root cause, Codex and Claude).

    Only the keys the conversation ASKED for (``asked``, from ``asked_fields``) are appended, as
    one JSON object — never anything else, and nothing at all for a caller that asked for no
    structured answer (a chat's "confidence", a plan's "status" stay out of the reply)."""
    if not asked or {"action", "confidence"} <= set(obj):
        return final                      # no structured answer asked for; or a decision
    extra = {k: v for k, v in obj.items() if k in asked and k not in protocol_reply.PROTOCOL_KEYS}
    if not extra:
        return final
    tail = _first_json_object(final[final.rfind("{"):]) if "{" in final else None
    if isinstance(tail, dict) and set(extra) <= set(tail):
        return final
    whole = _first_json_object(final) if final.strip().startswith(("{", "```")) else None
    if isinstance(whole, dict) and set(extra) <= set(whole):
        return final
    return f"{final}\n{json.dumps(extra)}" if final.strip() else json.dumps(extra)


def _first_json_object(text: str) -> Optional[dict]:
    """Best-effort extraction of the first balanced {...} JSON object."""
    s = _strip_fences(text)
    try:
        return json.loads(s)
    except Exception:
        pass
    start = s.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(s)):
            c = s[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
            else:
                if c == '"':
                    in_str = True
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        candidate = s[start : i + 1]
                        try:
                            return json.loads(candidate)
                        except Exception:
                            break
        start = s.find("{", start + 1)
    return None


from .tool_free_spawn import spawn_kwargs  # noqa: E402 — the one sandbox decision

class CliChatBrain:
    """The half of a CLI chat backend that has nothing to do with WHICH CLI it is.

    Rendering a conversation and our tool schemas into a prompt, insisting on one JSON object
    back, and reshaping that into the `(message, usage)` pair the OpenAI adapter returns is
    identical for every coding CLI. Three things differ: the binary, its argv, and where it
    reports token usage.

    Splitting it here is what makes a second subscription a subclass instead of a fork. The
    prompt especially is load-bearing and hard-won — it carries the fix for a model that
    reached for its own toolbelt instead of emitting JSON, a bug that only appeared once the
    registry crossed ~53 tools — and a copied prompt would drift from this one silently, in
    the direction of that bug.

    A subclass implements `_invoke` (prompt in, a dict carrying "result" out) and `_usage`.
    """

    #: What `create_text_response` calls the session when the CLI does not name one.
    _session_default = "cli"

    #: Whether this CLI can CONTINUE one of its sessions by id (`--resume`), so a chat turn can
    #: run as ONE session instead of a fresh process per tool step (BOSSAPP-1007; the same
    #: mechanics the coding pipeline's fix rounds use, code_agent._invoke). False keeps the
    #: adapter byte-identical to today — the engine-contract rule for engines without
    #: `caps.resume`. A True subclass implements `_invoke_resume`.
    _chat_resume = False

    #: The harness name this backend spends against — the key connected_engines and the role
    #: knobs use. Declared so capacity observations land on the right entitlement source
    #: without a second map from class to engine somewhere else.
    _engine_name = ""

    #: WHERE A CHAT CLI RUNS: decided per spawn by tool_free_spawn.spawn_kwargs from its real
    #: argv and working directory — as BOSS only when the model provably has no tools, else in
    #: the build's sandbox (PR #437 review). No adapter declares it for itself.

    def _invoke(self, prompt: str) -> dict:  # pragma: no cover - subclass responsibility
        raise NotImplementedError

    def _child_env(self) -> dict:
        """The CLI's environment, with the credential this install actually holds.

        Nothing was passed here, so the child inherited the API container's environment — and
        on an install whose token lives in a secret store that is empty. `claude -p` answered
        "Not logged in", the falling-back adapter read that as "this backend is not available
        here" and handed the operator the SECOND backend's error:

            IntegrationConfigurationError: OPENAI_API_KEY is not configured

        about a subscription that was connected, proved with a real turn, and stored. The
        coding harness had always resolved the stored credential; the chat never did, so the
        one interface a customer talks to was the one that could not reach the model.
        """
        from .agent_env import agent_environment
        from .claude_credential import resolve_for_pick, split_pick

        cred = resolve_for_pick(self.settings, split_pick(self.model_override)[0])
        self._billing = cred.billing
        env = cred.apply(agent_environment(os.environ))
        if self.reasoning_effort in self.THINKING_TOKENS:
            env["MAX_THINKING_TOKENS"] = str(self.THINKING_TOKENS[self.reasoning_effort])
        return env

    def _usage(self, data: dict) -> dict:  # pragma: no cover - subclass responsibility
        raise NotImplementedError

    def __init__(self, settings: Settings, *, model: Optional[str] = None):
        self.settings = settings
        #: Per-consumer model override. The chat agent runs on Opus while the coding pipeline
        #: keeps its own choice — one setting for both would make raising the chat's brain a
        #: decision about every build's cost.
        self.model_override = model or None

    # ---------------------------------------------------------------- prompt
    def _render_tools(self, tools: list[dict]) -> str:
        lines = ["AVAILABLE TOOLS:"]
        for t in tools:
            fn = t.get("function") or {}
            name = fn.get("name")
            desc = fn.get("description", "")
            params = fn.get("parameters") or {"type": "object", "properties": {}}
            lines.append(f"- {name}: {desc}")
            lines.append(f"  schema: {json.dumps(params)}")
        return "\n".join(lines)

    def _render_conversation(self, messages: list[dict], *,
                             emit_assistant: bool = True) -> str:
        """The conversation as prompt text. `emit_assistant=False` is the RESUMED step's form
        (BOSSAPP-1007): the model's own replies are already in the session's transcript, so
        they are read here only to name each tool result, never re-sent."""
        id_to_name: dict[str, str] = {}
        out: list[str] = []
        for m in messages:
            role = m.get("role")
            if role == "assistant" and not emit_assistant:
                for tc in (m.get("tool_calls") or []):
                    if tc.get("id"):
                        id_to_name[tc["id"]] = (tc.get("function") or {}).get("name")
                continue
            if role == "system":
                out.append(f"[SYSTEM INSTRUCTIONS]\n{m.get('content') or ''}")
            elif role == "user":
                out.append(f"[USER]\n{m.get('content') or ''}")
            elif role == "assistant":
                txt = m.get("content") or ""
                calls = m.get("tool_calls") or []
                rendered_calls = []
                for tc in calls:
                    fn = tc.get("function") or {}
                    nm = fn.get("name")
                    if tc.get("id"):
                        id_to_name[tc["id"]] = nm
                    rendered_calls.append(f"{nm}({fn.get('arguments') or '{}'})")
                seg = "[ASSISTANT]"
                if txt:
                    seg += f"\n{txt}"
                if rendered_calls:
                    seg += "\ncalled: " + "; ".join(rendered_calls)
                out.append(seg)
            elif role == "tool":
                nm = id_to_name.get(m.get("tool_call_id")) or "tool"
                out.append(f"[TOOL RESULT · {nm}]\n{m.get('content') or ''}")
        return "\n\n".join(out)

    def _build_prompt(self, messages: list[dict], tools: Optional[list[dict]]) -> str:
        convo = self._render_conversation(messages)
        if not tools:
            return (
                "You are the reasoning core of BOSS, an autonomous operations system. "
                "Continue the conversation below and provide your complete final answer "
                "as plain text, with no preamble. If the conversation asks you to end with a "
                "JSON object, end with exactly that JSON object.\n\n"
                f"=== CONVERSATION ===\n{convo}\n=== END ===\n\nYour final answer:"
            )
        return (
            "You are the reasoning core of BOSS, an autonomous operations system. BOSS — "
            "not you — drives the control loop and executes tools; you decide the single "
            "next step.\n\n"
            "You MUST reply with EXACTLY ONE JSON object and NOTHING else — no prose "
            "outside it, no markdown code fences.\n\n"
            "To call one or more tools this turn, reply:\n"
            '{"thought": "<brief reasoning>", "tool_calls": [{"name": "<tool>", "arguments": {<args>}}]}\n\n'
            "When you are completely done and need no more tools, reply:\n"
            '{"thought": "<brief reasoning>", "final": "<your complete final answer>"}\n\n'
            # THE LIST BELOW IS DATA, NOT A TOOLBELT.
            #
            # This process runs inside Claude Code, which has a tool system of its own. Given a
            # long "AVAILABLE TOOLS" list, the model stopped emitting JSON and started trying
            # to CALL those names through its own mechanism — they are denied, it retried,
            # burned every turn and the run ended `stop_reason: tool_use`, exit 1. It even
            # narrated the confusion, reporting that "ToolSearch" had failed: a Claude Code
            # concept that has nothing to do with BOSS. The pull scales with the size of the
            # list, so it appeared only once the registry crossed ~53 tools and looked like
            # whichever tool was added last had broken the console.
            "The following are BOSS's tools, not yours. You cannot invoke them and must not "
            "try; NAME one in the JSON above and BOSS executes it, then gives you the result "
            "on the next turn.\n\n"
            f"{self._render_tools(tools)}\n\n"
            "RULES:\n"
            "- Call tools to gather REAL data before asserting facts; never invent numbers, "
            "files, or page content.\n"
            "- Arguments MUST conform to the tool's schema.\n"
            "- Emit tool_calls only for tools listed above.\n"
            "- You have NO tools of your own here. Do not read files, search, or run "
            "commands yourself — you cannot, and attempting it wastes the turn. The tools "
            "listed above are executed by BOSS after you name them in JSON.\n"
            "- Keep 'thought' short. Put the actual deliverable in 'final'. If the "
            "conversation asks you to end with a JSON object (an outcome and named fields), "
            "make 'final' that JSON object itself.\n\n"
            f"=== CONVERSATION SO FAR ===\n{convo}\n=== END CONVERSATION ===\n\n"
            "Reply now with exactly one JSON object for the next step. Output the JSON "
            "directly as your message — do not attempt to use any tool of your own to do it:"
        )

    # ------------------------------------------------------------ turn session (BOSSAPP-1007)
    def _turn_state(self):
        """The open chat turn's session state, when THIS adapter may use it: a turn scope is
        open (services/cli_chat_session.py), the engine can resume, resuming has not failed
        this turn, and the session (if any) is this adapter's own. None means exactly today's
        per-step behaviour — which is also what every engine without `_chat_resume` keeps."""
        if not self._chat_resume:
            return None
        from .cli_chat_session import current

        state = current()
        if state is None or state.broken:
            return None
        if state.owner_adapter not in (None, id(self)):
            return None  # another backend's session is not ours to resume — or to break
        return state

    def _invoke_resume(self, prompt: str, session_id: str) -> dict:  # pragma: no cover
        raise NotImplementedError  # reached only when a subclass declares _chat_resume

    def _seed_session(self, state: Any, data: dict) -> None:
        """Record the session this call just started (or forked — the CLI issues a NEW id on
        every resume, so the latest is always the one to resume next). A CLI that named no
        session leaves the state as it was: nothing to resume, every call stays whole."""
        sid = str(data.get("session_id") or "").strip()
        if sid:
            state.session_id = sid
            state.owner_adapter = id(self)

    @staticmethod
    def _tool_names(tools: Optional[list[dict]]) -> set:
        return {str(((t or {}).get("function") or {}).get("name") or "") for t in (tools or [])}

    def _session_completion(self, state: Any, messages: list[dict],
                            tools: Optional[list[dict]]) -> dict:
        """One chat round-trip on the TURN'S session (BOSSAPP-1007): the turn's first call sends
        the whole prompt and starts the session; every later call RESUMES it and sends only what
        is new — tool results, user notices, schemas of newly found tools. The conversation so
        far, the tool schemas and the CLI's own preamble become warm cache instead of a fresh
        render per step (the same mechanics as the coding pipeline's fix rounds,
        code_agent._invoke).

        A resume that fails falls back to the per-step call for the REST of the turn
        (`state.broken`): resuming is an optimisation, never the answer. A turn deadline is not
        a resume failure — the turn is over, and a fresh full-prompt retry would only overrun
        it further."""
        if state.session_id is None:
            # The turn's first chat call: byte-identical prompt to the per-step path.
            data = self._invoke(self._build_prompt(messages, tools))
            state.fresh_calls += 1
            self._seed_session(state, data)
            if state.session_id:
                state.owner_convo = id(messages)
                state.sent_messages = len(messages)
                state.sent_tools = self._tool_names(tools)
            return data
        # A session exists. The SAME conversation list continues with a delta; a different one
        # (a later pass of the turn, or the loop after the decision seeded the session) resumes
        # with its whole prompt and takes ownership — correct either way, cheaper when owned.
        own = state.owner_convo == id(messages) and len(messages) >= state.sent_messages
        if own:
            new_messages = messages[state.sent_messages:]
            new_tools = [t for t in (tools or [])
                         if str(((t or {}).get("function") or {}).get("name") or "")
                         not in state.sent_tools]
            prompt = self._build_resume_prompt(new_messages, new_tools, bool(tools))
        else:
            prompt = self._build_prompt(messages, tools)
        from ..agent.transient import _looks_transient
        from .call_deadline import TurnDeadlineExceeded

        try:
            data = self._invoke_resume(prompt, state.session_id)
        except TurnDeadlineExceeded:
            raise  # the TURN is over; a fresh full-prompt retry would only overrun it further
        except Exception as exc:  # noqa: BLE001 — fall back to today's per-step behaviour
            if _looks_transient(exc):
                # A provider hiccup, not a resume fault: the caller's transient retry runs
                # this same call again, session intact (nothing here was mutated).
                raise
            state.broken = f"resume failed: {type(exc).__name__}"[:200]
            _log.info("chat session resume failed; per-step for the rest of the turn: %s", exc)
            return self._invoke(self._build_prompt(messages, tools))
        state.resumed_calls += 1
        self._seed_session(state, data)
        state.owner_convo = id(messages)
        state.sent_messages = len(messages)
        state.sent_tools = (state.sent_tools | self._tool_names(tools)) if own \
            else self._tool_names(tools)
        return data

    def _build_resume_prompt(self, new_messages: list[dict], new_tools: list[dict],
                             tools_offered: bool) -> str:
        """What a RESUMED step sends: only what the session has not seen. The session already
        holds the protocol rules, the tool schemas and the conversation (the turn's first
        prompt, `_build_prompt`); the closing line restates the one-JSON-object contract so a
        long turn cannot drift out of it. The model's own replies are already in the session's
        transcript, so assistant messages are never re-sent."""
        parts = [
            "CONTINUING THE SAME TURN. You are still the reasoning core of BOSS: BOSS — not "
            "you — drives the control loop and executes tools; you decide the single next "
            "step. Everything established above in this session stands. Below is only what "
            "happened since your last reply."]
        if new_tools:
            parts.append(
                "ADDITIONAL TOOLS NOW AVAILABLE. Like the earlier list, these are BOSS's "
                "tools, not yours — you cannot invoke them; NAME one in your JSON and BOSS "
                "executes it:\n" + self._render_tools(new_tools))
        rendered = self._render_conversation(new_messages, emit_assistant=False)
        parts.append(f"=== NEW SINCE YOUR LAST REPLY ===\n{rendered}\n=== END ===")
        if tools_offered:
            parts.append(
                "Reply now with EXACTLY ONE JSON object and NOTHING else — no prose outside "
                'it, no markdown code fences: {"thought": "<brief reasoning>", "tool_calls": '
                '[{"name": "<tool>", "arguments": {<args>}}]} to call tools, or '
                '{"thought": "<brief reasoning>", "final": "<your complete final answer>"} '
                "when you are done. Do not attempt to use any tool of your own.")
        else:
            parts.append(
                "Now write your complete final answer to the person as plain text — no JSON, "
                "no code fences, no preamble.")
        return "\n\n".join(parts)

    # ---------------------------------------------------------------- api
    def create_chat_completion(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        tool_choice: str = "auto",
    ) -> Tuple[dict, dict]:
        state = self._turn_state()
        if state is not None:
            data = self._session_completion(state, messages, tools)
        else:
            prompt = self._build_prompt(messages, tools)
            data = self._invoke(prompt)
        usage = self._usage(data)
        result_text = data.get("result") or ""

        if not tools:
            # THE ANSWER, NOT THE PROTOCOL. On the last step of a tool loop (no tools offered)
            # the model often keeps the shape the conversation taught it and answers
            # {"thought": …, "tool_calls": […]} or {"thought": …, "final": …} — and that JSON
            # reached the person as the reply (battle test, retry-existing-step). Its "final"
            # is the answer; a call it can no longer make is dropped and its thought kept.
            text_out = _unwrapped_final(result_text)
            structure = protocol_reply.parse(result_text)
            if structure and protocol_reply.PROTOCOL_KEYS & set(structure):
                text_out = _with_answer_fields(text_out, structure, asked_fields(messages))
            message = {"content": text_out, "tool_calls": None,
                       "raw": {"role": "assistant", "content": text_out}}
            if structure and protocol_reply.PROTOCOL_KEYS & set(structure):
                # The loop must know this was a decision structure, not an answer: its thought
                # is not one (agent/engine_agent.py asks again for prose).
                message["protocol"] = structure
            return message, usage

        # THE PROTOCOL OBJECT, READ AT ITS START (protocol_reply): at the top of the reply, or
        # where it begins after some prose — never the first balanced object nested inside it,
        # which for a reply missing one brace was a tool call's `arguments`.
        obj = protocol_reply.parse_embedded(result_text)
        if not isinstance(obj, dict):
            # Could not parse an action — treat the text as a final answer so the
            # loop terminates gracefully rather than spinning (never the raw protocol JSON).
            text_out = _unwrapped_final(result_text)
            return (
                {"content": text_out, "tool_calls": None,
                 "raw": {"role": "assistant", "content": text_out}},
                usage,
            )

        thought = obj.get("thought") or ""
        raw_calls = obj.get("tool_calls")
        if not raw_calls and isinstance(obj.get("tool_call"), dict):
            raw_calls = [obj["tool_call"]]

        if raw_calls:
            tool_calls = []
            raw_tool_calls = []
            for i, c in enumerate(raw_calls):
                if not isinstance(c, dict) or not c.get("name"):
                    continue
                args = protocol_reply.call_arguments(c)
                args_str = args if isinstance(args, str) else json.dumps(args or {})
                cid = f"call_{i + 1}"
                tool_calls.append({"id": cid, "name": c["name"], "arguments": args_str})
                raw_tool_calls.append({
                    "id": cid, "type": "function",
                    "function": {"name": c["name"], "arguments": args_str},
                })
            if tool_calls:
                return (
                    {
                        "content": thought or None,
                        "tool_calls": tool_calls,
                        "raw": {"role": "assistant", "content": thought or None, "tool_calls": raw_tool_calls},
                    },
                    usage,
                )

        # final answer
        final = obj.get("final")
        if final is None:
            final = thought or result_text
        if not isinstance(final, str):
            final = json.dumps(final)
        final = _with_answer_fields(final, obj, asked_fields(messages))
        return (
            {"content": final, "tool_calls": None,
             "raw": {"role": "assistant", "content": final}},
            usage,
        )

    def create_text_response(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Tuple[str, str, dict]:
        # A ONE-SHOT TEXT RESPONSE IS A GENERATION, on the same lean form as the plain answer:
        # for the Claude CLI that is its own short system prompt and nothing of Claude Code's
        # toolbelt (ClaudeCliAdapter._invoke_plain); every other CLI gets the prompt as before.
        #
        # EVERY CLI CHAT ENGINE PASSES THROUGH HERE, which is why the capacity observation
        # sits on the base rather than in each adapter's own raise. The chat and panel path's
        # llm_calls row is written one layer up — the router's recording wrapper
        # (model_routing.project_chat_adapter -> RecordedChatAdapter / FailoverChatAdapter,
        # BOSSAPP-998) — but that wrapper records with the ambient context, which a bare
        # adapter call may not carry; this observation kept working through that gap.
        try:
            data = self._invoke_plain(system_prompt or "", prompt)
        except Exception as exc:  # noqa: BLE001 — observed, then re-raised unchanged
            self._observe_capacity(ok=False, error=str(exc))
            raise
        self._observe_capacity(ok=True, error=None)
        self._seed_turn_session(data)
        return (data.get("session_id", self._session_default),
                (data.get("result") or ""), self._usage(data))

    def create_plain_answer(self, system_prompt: str, prompt: str) -> Tuple[str, dict]:
        """One completion with no tools at all, for subject_answer's first answer.

        The base form is the text response on the adapter's own terms; the Claude CLI overrides
        `_invoke_plain` to drop Claude Code's own ~34k-token system prompt as well.
        """
        try:
            data = self._invoke_plain(system_prompt, prompt)
        except Exception as exc:  # noqa: BLE001 — observed, then re-raised unchanged
            self._observe_capacity(ok=False, error=str(exc))
            raise
        self._observe_capacity(ok=True, error=None)
        self._seed_turn_session(data)
        return (data.get("result") or ""), self._usage(data)

    def _seed_turn_session(self, data: dict) -> None:
        """THE MERGED DECISION CALL (BOSSAPP-1006). A chat turn's first model call is the
        router's turn decision — a lean one-shot through here — and it used to leave nothing
        behind: the tool loop then opened a session of its own. Inside a turn scope, the
        turn's FIRST completed call now names the session the rest of the turn resumes
        (the merge the kernel's decision reading proved: decide and work in ONE conversation,
        agent_decision._ask_reading_on_kernel). Never resumes, never overwrites: a generation
        made mid-turn joins nothing."""
        state = self._turn_state()
        if state is not None and state.session_id is None:
            self._seed_session(state, data)

    def _invoke_plain(self, system_prompt: str, prompt: str) -> dict:
        return self._invoke(f"{system_prompt}\n\n{prompt}" if system_prompt else prompt)

    def _observe_capacity(self, *, ok: bool, error: Optional[str]) -> None:
        """Fold this call's outcome into what BOSS knows about the provider's capacity.

        Never raises: an adapter must not fail a call because a bookkeeping write did.
        """
        try:
            from .llm_telemetry import get_llm_context
            from .provider_limits import record_call_outcome
            engine_name = getattr(self, "_engine_name", "")
            ctx = get_llm_context()
            db_engine, project_id = ctx.get("db_engine"), ctx.get("project_id")
            if not engine_name or not db_engine or not project_id:
                return
            with db_engine.begin() as connection:
                record_call_outcome(connection, getattr(self, "settings", None),
                                    str(project_id), engine_name,
                                    ok=ok, error=error)
        except Exception:  # noqa: BLE001
            return

class ClaudeCliAdapter(CliChatBrain):
    """Claude Code (`claude -p`) as a raw completion backend."""

    _session_default = "claude-cli"
    _engine_name = "claude_code"
    #: Claude Code resumes a session by id (`--resume` — the engine contract's caps.resume,
    #: and what the coding pipeline's fix rounds already ride): a chat turn runs as ONE
    #: session, each tool step a delta on it (BOSSAPP-1007).
    _chat_resume = True
    #: The engine contract's reasoning effort, as Claude Code's thinking budget
    #: (MAX_THINKING_TOKENS): None leaves the CLI's own default.
    reasoning_effort = None
    THINKING_TOKENS = {"low": 4_000, "medium": 16_000, "high": 31_999}

    def set_reasoning_effort(self, effort: str) -> str:
        """engine_contract.apply_reasoning_effort, mapped onto Claude Code's extended-thinking
        budget (the ``MAX_THINKING_TOKENS`` the CLI reads)."""
        self.reasoning_effort = effort
        return (f"claude_code thinks up to {self.THINKING_TOKENS[effort]:,} tokens this turn "
                f"({effort} effort)")

    # ---------------------------------------------------------------- cli
    def _claude_bin(self) -> str:
        configured = getattr(self.settings, "claude_cli_path", None) or "claude"
        if configured == "claude":
            local = Path.home() / ".local" / "bin" / "claude"
            if local.exists():
                return str(local)
        return configured

    def _scratch_dir(self) -> str:
        # Run in an empty dir so the CLI doesn't load a project's CLAUDE.md: outside BOSS's own
        # tree, which may be read-only (scratch.py, BOSSAPP-1449).
        from .scratch import scratch_dir

        return scratch_dir("claude")

    # NO BUILT-IN TOOLS, so Claude is a pure reasoning brain: BOSS, not Claude, controls all
    # data access and actions. `--tools ""` is the CLI's own switch for that (its --help: 'Use
    # "" to disable all tools'), so nothing here names a tool. A written deny list did, and went
    # stale both ways: Claude Code 2.1 dropped MultiEdit and a deny rule naming an unknown tool
    # makes `claude -p` exit 1 — every meeting step failed with 'Permission deny rule
    # "MultiEdit" matches no known tool' — while it had added tools the list never named
    # (Cron*, EnterWorktree, DesignSync, …: 26 built-ins, measured on boss-1, 0 with this flag).
    # (An empty --allowedTools does NOT disable server tools like WebSearch; --tools "" does.)
    #
    # AND NO TOOLBELT OF ITS OWN BEYOND THE BUILT-INS. `--tools ""` leaves every MCP server the
    # CLI finds in its own config — and the connectors a claude.ai login brings — loaded and
    # CALLABLE (asked on a Mac with the flag: "Yes — I currently have callable tools (the boss
    # MCP tool set and the claude_ai_Claude_Docs tool set)"). `--strict-mcp-config` with no
    # `--mcp-config` loads none; `--disable-slash-commands` drops the skills. Every call: BOSS
    # never wants the CLI to reach for anything itself.
    _NO_BUILTIN_TOOLS = ("--strict-mcp-config", "--disable-slash-commands", "--tools", "")

    #: THE FIRST ANSWER'S PER-CALL OVERHEAD, MEASURED (this Mac, Claude Code 2.1.284, a
    #: one-word reply): Claude Code's own system prompt is ~34,000 input tokens on every `-p`
    #: call; with `--system-prompt` it is ~450. An answer-from-the-record call has no use for an
    #: agentic coding persona, and no tools, so it runs on its own short prompt, one turn, and
    #: with no MCP servers loaded (subject_answer.py).
    #:
    #: EVERY ONE-SHOT GENERATION RUNS THIS WAY, not only the first answer: `create_text_response`
    #: (a workflow's `model.generate_text`, meetings, routing) and `stream_text_response` (talks).
    #: They used to run under Claude Code's own system prompt — an agentic coding persona whose
    #: "auto memory" section says when to read memories, with the user's CLAUDE.md and every MCP
    #: server's instructions — while holding no tool to act on any of it. On boss-1 a "Trend to
    #: content" assess step, asked what "we" have standing to say, answered
    #:     I'll check memory for context on who "we" are …  **Tool: skill**
    #: and that preamble SUCCEEDED as the step's text; the next step wrote "no angle" about it.
    _PLAIN_FLAGS = ("--max-turns", "2")

    #: The system prompt a generation runs on when its caller gives none. It replaces Claude
    #: Code's own, so nothing in the call mentions a tool, a file or a memory to go and read.
    GENERATION_SYSTEM = (
        "You write the answer you are asked for, directly, as plain text. Everything you need "
        "is in the request: you have no tools, no files and no memory in this call. Do not "
        "announce what you will do and do not try to look anything up — reply with the answer "
        "itself.")

    def _invoke_plain(self, system_prompt: str, prompt: str) -> dict:
        return self._invoke(prompt, system_prompt=(system_prompt or self.GENERATION_SYSTEM))

    @staticmethod
    def _tool_attempt(data: Any) -> Optional[str]:
        """What the CLI's OWN result says about a tool attempt in a call that had no tools, or
        None when the model answered in one turn. Read from its metadata, never from the text:
        `permission_denials` (it named a tool and was refused), `num_turns` above one (a tool
        round-trip), `stop_reason: tool_use`, `terminal_reason: max_turns`, or any subtype but
        success. Measured on Claude Code 2.1.284: a denied MCP call that ends the reply comes back
        `subtype: success, num_turns: 2, permission_denials: [...]` and exit 0, its `result` the
        model's last words ("Permission for that tool wasn't granted, so I'll stop here."); one
        cut at the turn ceiling is `error_max_turns`, `is_error: true`, exit 1."""
        if not isinstance(data, dict) or data.get("type", "result") != "result":
            return None
        said: list[str] = []
        denied = [str((d or {}).get("tool_name") or "a tool")
                  for d in (data.get("permission_denials") or []) if isinstance(d, dict)]
        if denied:
            said.append("tried " + ", ".join(dict.fromkeys(denied)))
        if str(data.get("stop_reason") or "") == "tool_use":
            said.append("stopped on a tool call")
        if str(data.get("terminal_reason") or "") == "max_turns" \
                or str(data.get("subtype") or "") == "error_max_turns":
            said.append("hit the turn limit")
        try:
            turns = int(data.get("num_turns") or 0)
        except (TypeError, ValueError):
            turns = 0
        if turns > 1:
            said.append(f"took {turns} turns")
        return "; ".join(said) or None

    @classmethod
    def _judge_generation(cls, data: Any) -> None:
        """A generation that reached for a tool did not answer: raise a model failure
        (model_failures.NO_DIRECT_ANSWER) rather than hand its preamble on as the answer."""
        from .model_failures import NO_DIRECT_ANSWER

        attempt = cls._tool_attempt(data)
        if attempt:
            raise RuntimeError(
                f"the model {NO_DIRECT_ANSWER} ({attempt}): a text generation has no tools, so "
                f"what it returned is not an answer — "
                f"{str((data or {}).get('result') or '')[:160]!r}")

    def _command(self, prompt: str, system_prompt: Optional[str], *,
                 output: tuple[str, ...] = ("--output-format", "json"),
                 resume: Optional[str] = None) -> tuple[list[str], bool]:
        """The `claude -p` command for one call, and whether the prompt goes on stdin."""
        # A LONG CONVERSATION IS NOT AN ARGUMENT. Linux caps a single argv entry at
        # MAX_ARG_STRLEN (128 KiB), and this prompt is the whole conversation plus ~48 tool
        # schemas — so a thread that had been going a while died with
        # `OSError: [Errno 7] Argument list too long: 'nice'`, which reached the operator as "I
        # could not answer that". The prompt goes on stdin once it is large; small ones keep the
        # argv form so nothing changes for the common case.
        via_stdin = len(prompt.encode("utf-8", "ignore")) > 96_000
        # A PROMPT IS NEVER A FLAG (tool_free_spawn): `-p` takes no value, so a prompt starting
        # with `-` ("--mcp-config=…", or a "- " list) would be parsed by the CLI as an option.
        # It goes on stdin, where it can only be text.
        via_stdin = via_stdin or prompt.startswith("-")
        cmd = [
            self._claude_bin(),
            *(("-p",) if via_stdin else ("-p", prompt)),
            *output,
            # NOT 2. A TURN SPENT REACHING FOR A BLOCKED TOOL WAS FATAL.
            #
            # BOSS drives the loop and this process is meant to be pure reasoning, so Claude
            # Code's own tools are denied. But denying them does not stop the model from
            # TRYING: it burns a turn, gets refused, and with a 2-turn ceiling the run ends at
            # `stop_reason: tool_use` and exits 1 — which surfaced as "I could not answer
            # that" for every tool-using question in the console.
            #
            # It was latent and count-sensitive: 52 registered tools answered fine and the
            # 53rd tipped it over, so it would have looked like whichever tool was added last
            # broke the console. Leave room to recover from one stray attempt.
            # A generation (its own --system-prompt) has no BOSS tool list to recover into, so a
            # tool attempt there is judged as a failure instead (_judge_generation).
            *(("--max-turns", "6") if system_prompt is None else self._PLAIN_FLAGS),
            # VARIADIC: `--tools` takes every argument up to the next flag, so it never sits
            # last before a positional prompt — the prompt is passed with -p above.
            *self._NO_BUILTIN_TOOLS,  # pure completion, no tool use
        ]
        if system_prompt is not None:
            cmd += ["--system-prompt", system_prompt]
        if resume:
            # THE TURN'S ONE SESSION (BOSSAPP-1007), the coding pipeline's own fix-round
            # mechanics (code_agent._invoke): the conversation so far rides the warm prompt
            # cache as a READ instead of being re-rendered and re-ingested per tool step.
            cmd += ["--resume", resume]
        from .claude_credential import split_pick
        from .model_router.compat import fits

        model = split_pick(self.model_override or getattr(self.settings, "claude_cli_model", None))[1]

        if model and fits("claude_code", model):
            cmd += ["--model", model]
        elif model:
            # THE LAST LINE (model_router.compat): an OpenAI/Gemini name never reaches claude.
            _log.warning("claude cannot run model %s; using its own default", model)
        return cmd, via_stdin

    def _timeouts(self) -> tuple[float, int]:
        own_timeout = int(getattr(self.settings, "claude_cli_timeout", 240) or 240)
        # NO CALL OUTLIVES ITS TURN (call_deadline.py): the CLI's own 240 s is a ceiling, and
        # inside a chat turn the turn's remaining time is the real one.
        from .call_deadline import bounded_timeout

        return bounded_timeout(own_timeout), own_timeout

    def _timed_out(self, timeout: float, own_timeout: int) -> Exception:
        from .call_deadline import TurnDeadlineExceeded, deadline_cut

        if deadline_cut(timeout, own_timeout):
            return TurnDeadlineExceeded(
                f"the turn's time ran out while the model was still working "
                f"({int(timeout)}s for this call)")
        return RuntimeError(f"claude CLI timed out after {int(timeout)}s")

    def _invoke_resume(self, prompt: str, session_id: str) -> dict:
        return self._invoke(prompt, resume=session_id)

    def _invoke(self, prompt: str, *, system_prompt: Optional[str] = None,
                resume: Optional[str] = None) -> dict:
        # One "Not logged in" is a report, not a verdict (model_failures.confirm_login_rejection).
        # A governed receipt cannot hide that second process on the same key.
        def once() -> dict:
            if resume:
                return self._invoke_once(prompt, system_prompt=system_prompt, resume=resume)
            # Without a session, the exact call shape subclasses have always overridden
            # (AgentSdkChatAdapter's _invoke_once takes no resume and never sees one).
            return self._invoke_once(prompt, system_prompt=system_prompt)

        from .openai_adapter import in_single_attempt

        if in_single_attempt():
            return once()
        from .model_failures import confirm_login_rejection

        return confirm_login_rejection(once)

    def _invoke_once(self, prompt: str, *, system_prompt: Optional[str] = None,
                     resume: Optional[str] = None) -> dict:
        timeout, own_timeout = self._timeouts()
        cmd, via_stdin = self._command(prompt, system_prompt, resume=resume)
        try:
            # Mostly network wait, but it is still a node process in the API's container and
            # nothing here is latency-critical. See services/scheduling.py.
            argv, cwd = low_priority(cmd), self._scratch_dir()
            proc = owned_process.run(
                argv,
                input=(prompt if via_stdin else None),
                stdin=(None if via_stdin else subprocess.DEVNULL),
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd,
                env=self._child_env(),
                **spawn_kwargs(argv, cwd),
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "claude CLI not found. Install Claude Code and ensure `claude` is on PATH."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise self._timed_out(timeout, own_timeout) from exc
        generation = system_prompt is not None
        if proc.returncode != 0:
            if generation:
                # A run cut at the turn ceiling exits 1 with its result on stdout. That is the
                # model's turn failing, not the backend being down — "exited 1" would read as
                # unavailable to FallingBackAdapter and move the call to another brain.
                try:
                    self._judge_generation(json.loads(proc.stdout or ""))
                except ValueError:
                    pass
            raise RuntimeError(
                f"claude CLI exited {proc.returncode}: {(proc.stderr or proc.stdout or '')[:300]}"
            )
        try:
            data = json.loads(proc.stdout)
        except Exception as exc:
            raise RuntimeError(f"claude CLI returned non-JSON: {proc.stdout[:300]}") from exc
        if generation:
            self._judge_generation(data)
        if data.get("is_error"):
            raise RuntimeError(f"claude CLI error: {data.get('result') or data.get('subtype')}")
        return data

    # ---------------------------------------------------------------- streaming
    #: `stream-json` with partial messages: one JSON event per line, the reply's text arriving
    #: as `content_block_delta`/`text_delta` events while the model writes it, then a `result`
    #: event shaped exactly like `--output-format json`'s single object (so `_usage` reads it).
    _STREAM_OUTPUT = ("--output-format", "stream-json", "--verbose", "--include-partial-messages")

    def stream_text_response(self, prompt: str, system_prompt: Optional[str] = None,
                             model: Optional[str] = None) -> Iterator[Any]:
        """`create_text_response`, as the model writes it: yields each piece of text as it
        arrives, then the usage dict. A talk shows the words as they come instead of thinking
        dots for the whole of a 20-60 s reply (agent_converse._call).

        Same prompt, flags, credential, timeout and capacity observation as the one-shot form;
        closing the generator (the person pressed Stop, or left) ends the CLI process.
        """
        # A generation, on the same lean form as create_text_response (_invoke_plain).
        try:
            yield from self._stream_confirming_login(
                prompt, system_prompt or self.GENERATION_SYSTEM)
        except Exception as exc:  # noqa: BLE001 — observed, then re-raised unchanged
            self._observe_capacity(ok=False, error=str(exc))
            raise
        self._observe_capacity(ok=True, error=None)

    def _stream_confirming_login(self, prompt: str, system_prompt: str) -> Iterator[Any]:
        """`_stream`, asked once more when it is refused as a login before saying anything —
        the streaming form of model_failures.confirm_login_rejection. Once text has been
        shown, nothing is repeated: the person already has part of an answer."""
        from .model_failures import LOGIN_RECHECK_SECONDS, is_login_rejected

        said_anything = False
        try:
            for piece in self._stream(prompt, system_prompt):
                said_anything = said_anything or isinstance(piece, str)
                yield piece
            return
        except Exception as error:  # noqa: BLE001 — only a login refusal is looked at again
            if said_anything or not is_login_rejected(error):
                raise
        time.sleep(LOGIN_RECHECK_SECONDS)
        yield from self._stream(prompt, system_prompt)

    def _stream(self, prompt: str, system_prompt: str) -> Iterator[Any]:
        timeout, own_timeout = self._timeouts()
        cmd, via_stdin = self._command(prompt, system_prompt, output=self._STREAM_OUTPUT)
        try:
            argv, cwd = low_priority(cmd), self._scratch_dir()
            proc = owned_process.popen(
                argv,
                stdin=(subprocess.PIPE if via_stdin else subprocess.DEVNULL),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
                cwd=cwd, env=self._child_env(), **spawn_kwargs(argv, cwd),
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "claude CLI not found. Install Claude Code and ensure `claude` is on PATH."
            ) from exc
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            proc.kill()

        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        # stderr is drained on the side: a chatty CLI must not fill the pipe and stall stdout.
        errors: list[str] = []
        drain = threading.Thread(target=lambda: errors.append(proc.stderr.read() or ""),
                                 daemon=True)
        timer.start()
        drain.start()
        result: Optional[dict] = None
        raw: list[str] = []
        try:
            if via_stdin:
                proc.stdin.write(prompt)
                proc.stdin.close()
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    raw.append(line)
                    continue
                kind = event.get("type")
                if kind == "stream_event":
                    delta = (event.get("event") or {}).get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        yield str(delta["text"])
                elif kind == "result":
                    result = event
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        drain.join(timeout=1)
        if expired.is_set():
            raise self._timed_out(timeout, own_timeout)
        if result is None:
            said = ("".join(errors) or "\n".join(raw))[:300]
            raise RuntimeError(f"claude CLI exited {proc.returncode}: {said}")
        # Before is_error: a run cut at the turn ceiling is the model's failure, named as such.
        self._judge_generation(result)
        if result.get("is_error"):
            raise RuntimeError(
                f"claude CLI error: {result.get('result') or result.get('subtype')}")
        yield self._usage(result)

    def _child_env(self) -> dict:
        """The CLI's environment, with the credential this install actually holds.

        Nothing was passed here, so the child inherited the API container's environment — and
        on an install whose token lives in a secret store that is empty. `claude -p` answered
        "Not logged in", the falling-back adapter read that as "this backend is not available
        here" and handed the operator the SECOND backend's error:

            IntegrationConfigurationError: OPENAI_API_KEY is not configured

        about a subscription that was connected, proved with a real turn, and stored. The
        coding harness had always resolved the stored credential; the chat never did, so the
        one interface a customer talks to was the one that could not reach the model.
        """
        from .agent_env import agent_environment
        from .claude_credential import resolve_for_pick, split_pick

        # WHICH CREDENTIAL, AND WHO PAYS (claude_credential, included_spend.py): the
        # subscription for its login, money for the console's Anthropic API key or an
        # ANTHROPIC_API_KEY in the environment. Exactly one of them reaches the child.
        cred = resolve_for_pick(self.settings, split_pick(self.model_override)[0])
        self._billing = cred.billing
        env = cred.apply(agent_environment(os.environ))
        if self.reasoning_effort in self.THINKING_TOKENS:
            env["MAX_THINKING_TOKENS"] = str(self.THINKING_TOKENS[self.reasoning_effort])
        return env

    def _usage(self, data: dict) -> dict:
        u = data.get("usage") or {}
        # Cache tokens tracked SEPARATELY (BOSS-280 P1): folding them into prompt_tokens
        # priced cache reads as full-price input on the estimate path, making cache savings
        # invisible-to-negative. prompt_tokens = genuinely new input only.
        prompt_tokens = int(u.get("input_tokens") or 0)
        cache_read = int(u.get("cache_read_input_tokens") or 0)
        cache_write = int(u.get("cache_creation_input_tokens") or 0)
        completion = int(u.get("output_tokens") or 0)
        model_usage = data.get("modelUsage") or {}
        # primary (non-haiku helper) model name, else configured/default
        primary = None
        for name in model_usage:
            if "haiku" not in name:
                primary = name
                break
        primary = (primary or (next(iter(model_usage), None)) or self.model_override
                   or getattr(self.settings, "claude_cli_model", None) or "claude-cli")
        from .openai_adapter import list_price_cost_usd_micros

        cost = data.get("total_cost_usd")
        total_tokens = prompt_tokens + cache_read + cache_write + completion
        usage = {
            "model": primary,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "total_tokens": total_tokens,
        }
        # BOSSAPP-782: price CLI calls at list from tokens when token counts and list price are
        # known (Claude CLI reports Sonnet 5 at ~1.8x list price). Preserve the CLI's reported
        # figure for auditability and fall back to it only when tokens are absent or unpriced.
        list_micros, price_known = list_price_cost_usd_micros(usage)
        cli_micros = int(round(float(cost) * 1_000_000)) if cost is not None else None
        if cli_micros is not None:
            usage["cli_reported_cost_usd_micros"] = cli_micros
        if total_tokens > 0 and price_known:
            usage["cost_usd_micros"] = list_micros
        elif cli_micros is not None:
            usage["cost_usd_micros"] = cli_micros
        elif total_tokens > 0:
            usage["cost_usd_micros"] = list_micros
        usage["billing"] = getattr(self, "_billing", None) or BILLING_SUBSCRIPTION
        return usage



def claude_cli_billing(settings: Settings) -> str:
    """Whether the Claude CLI on this install runs on a subscription login or an API key —
    the same resolution its child environment makes (included_spend.py). Never raises."""
    try:
        adapter = ClaudeCliAdapter(settings)
        adapter._child_env()
        return adapter._billing
    except Exception:  # noqa: BLE001 — the CLI path BOSS ships is the subscription login
        return BILLING_SUBSCRIPTION


class FallingBackAdapter:
    """Claude first; the previous backend if Claude cannot be reached at all.

    Raising the chat agent's brain must not be a way to take chat down. The Claude path shells
    out to a binary that has to exist, be authenticated, and answer inside a timeout — three
    things that are true in the API container and need not be true everywhere, forever.

    The distinction that matters: an INFRASTRUCTURE failure (binary missing, not logged in,
    process timed out) is not an answer, and falling back gets the operator a reply. A MODEL
    failure — bad JSON, a refusal, an empty completion — is an answer of sorts and belongs to
    the caller's own retry logic, which already knows how to press it. Falling back on those
    would silently downgrade the brain the moment the good one had a bad turn, and nobody
    would ever see it happen.
    """

    #: Substrings that mean "this backend is not available here", not "the model did badly".
    _UNAVAILABLE = ("cli not found", "not found. install", "timed out after",
                    "exited 1", "exited 127", "not logged in", "authentication",
                    "credit balance", "usage limit", "rate limit")

    def __init__(self, primary, fallback, *, on_fallback=None):
        self.primary = primary
        self.fallback = fallback
        self._on_fallback = on_fallback
        #: Which one actually answered last, so it can be reported rather than guessed at.
        self.last_backend = ""

    def _unavailable(self, exc: BaseException) -> bool:
        from .call_deadline import TurnDeadlineExceeded

        # THE TURN RAN OUT, NOT THE BACKEND. Asking the fallback brain the same question from
        # the start would only spend more of a person's wait (call_deadline.py).
        if isinstance(exc, TurnDeadlineExceeded):
            return False
        blob = f"{type(exc).__name__}: {exc}".lower()
        return any(marker in blob for marker in self._UNAVAILABLE)

    def create_chat_completion(self, messages, tools=None, **kwargs):
        primary_error = None
        try:
            out = self.primary.create_chat_completion(messages, tools=tools, **kwargs)
            self.last_backend = type(self.primary).__name__
            return out
        except Exception as exc:  # noqa: BLE001
            if not self._unavailable(exc):
                raise
            primary_error = exc
            _log.warning("chat brain unavailable (%s); falling back to %s",
                         exc, type(self.fallback).__name__)
            if self._on_fallback:
                try:
                    self._on_fallback(exc)
                except Exception:  # noqa: BLE001 — reporting must not break answering
                    pass
        try:
            out = self.fallback.create_chat_completion(messages, tools=tools, **kwargs)
        except Exception as fallback_exc:  # noqa: BLE001
            # THE FIRST FAILURE IS THE REAL ONE. Reporting the second hides a CLI that said
            # exactly what was wrong behind a backend the operator never chose.
            raise RuntimeError(
                f"{primary_error} (and the fallback failed too: {fallback_exc})") from primary_error
        self.last_backend = type(self.fallback).__name__
        return out

    def create_plain_answer(self, system_prompt, prompt):
        """subject_answer's one call, on the same fallback terms as the chat one. A fallback
        without the lean path gets an ordinary tool-less chat completion."""
        primary_error = None
        try:
            plain = getattr(self.primary, "create_plain_answer", None)
            if callable(plain):
                out = plain(system_prompt, prompt)
            else:
                msg, usage = self.primary.create_chat_completion(
                    [{"role": "system", "content": system_prompt},
                     {"role": "user", "content": prompt}], tools=None)
                out = (str(msg.get("content") or ""), usage)
            self.last_backend = type(self.primary).__name__
            return out
        except Exception as exc:  # noqa: BLE001
            if not self._unavailable(exc):
                raise
            primary_error = exc
            _log.warning("chat brain unavailable (%s); falling back to %s",
                         exc, type(self.fallback).__name__)
            if self._on_fallback:
                try:
                    self._on_fallback(exc)
                except Exception:  # noqa: BLE001 — reporting must not break answering
                    pass
        try:
            msg, usage = self.fallback.create_chat_completion(
                [{"role": "system", "content": system_prompt},
                 {"role": "user", "content": prompt}], tools=None)
        except Exception as fallback_exc:  # noqa: BLE001
            raise RuntimeError(
                f"{primary_error} (and the fallback failed too: {fallback_exc})") from primary_error
        self.last_backend = type(self.fallback).__name__
        return str(msg.get("content") or ""), usage

    @property
    def stream_text_response(self):
        """The primary's stream, on the same fallback terms: a backend that is not available
        before its first word falls back (streaming if the fallback can, else its whole
        answer). Once words have reached the person, a failure is the answer's, never a cue
        to start again on another backend. None when the primary cannot stream."""
        primary = getattr(self.primary, "stream_text_response", None)
        if not callable(primary):
            return None

        def stream(prompt, system_prompt=None, model=None):
            spoke = False
            try:
                for piece in primary(prompt, system_prompt=system_prompt, model=model):
                    spoke = spoke or not isinstance(piece, dict)
                    yield piece
                self.last_backend = type(self.primary).__name__
                return
            except Exception as exc:  # noqa: BLE001
                if spoke or not self._unavailable(exc):
                    raise
                primary_error = exc
                _log.warning("chat brain unavailable (%s); falling back to %s",
                             exc, type(self.fallback).__name__)
                if self._on_fallback:
                    try:
                        self._on_fallback(exc)
                    except Exception:  # noqa: BLE001 — reporting must not break answering
                        pass
            try:
                other = getattr(self.fallback, "stream_text_response", None)
                if callable(other):
                    yield from other(prompt, system_prompt=system_prompt, model=model)
                else:
                    reply = self.fallback.create_text_response(
                        prompt, system_prompt=system_prompt, model=model)
                    yield str(reply[1] if isinstance(reply, tuple) and len(reply) > 1 else reply)
                    if isinstance(reply, tuple) and len(reply) > 2 and isinstance(reply[2], dict):
                        yield reply[2]
            except Exception as fallback_exc:  # noqa: BLE001
                raise RuntimeError(f"{primary_error} (and the fallback failed too: "
                                   f"{fallback_exc})") from primary_error
            self.last_backend = type(self.fallback).__name__

        return stream

    def create_text_response(self, prompt, system_prompt=None, model=None):
        """The one-shot completion, on the same terms as the chat one.

        MEETINGS USE THIS AND THIS ONLY. The panel calls `create_text_response`; both CLI
        adapters inherit it from CliChatBrain and this wrapper did not have it at all — so
        routing meetings at a subscription, which is what the setting labelled "Console chat,
        agents and meetings" promises, would have raised AttributeError instead of the
        OPENAI_API_KEY error it was meant to replace. A wrapper that implements half of the
        interface it wraps is a fallback that only works for the callers somebody tested.
        """
        primary_error = None
        try:
            out = self.primary.create_text_response(
                prompt, system_prompt=system_prompt, model=model)
            self.last_backend = type(self.primary).__name__
            return out
        except Exception as exc:  # noqa: BLE001
            if not self._unavailable(exc):
                raise
            primary_error = exc
            _log.warning("chat brain unavailable (%s); falling back to %s",
                         exc, type(self.fallback).__name__)
            if self._on_fallback:
                try:
                    self._on_fallback(exc)
                except Exception:  # noqa: BLE001 — reporting must not break answering
                    pass
        try:
            out = self.fallback.create_text_response(
                prompt, system_prompt=system_prompt, model=model)
        except Exception as fallback_exc:  # noqa: BLE001
            raise RuntimeError(
                f"{primary_error} (and the fallback failed too: {fallback_exc})") from primary_error
        self.last_backend = type(self.fallback).__name__
        return out


#: What the console calls these engines, mapped onto what this factory calls them.
#:
#: The console shows one vocabulary everywhere — `claude_code` is the name in the role pickers,
#: in detection and on the Connect button — and this factory has always spelled it
#: `claude_cli`. An operator who chose `claude_code` for the chat would otherwise land in the
#: `engine != "claude_cli"` branch and get the OpenAI adapter, which is the exact failure this
#: is meant to remove.
_CHAT_ENGINE_ALIASES = {
    "claude_code": "claude_cli",
    "claude": "claude_cli",
    "anthropic": "claude_cli",
    "codex_cli": "codex",
    "openai": "native",
}


def openai_fallback_usable(settings: Settings) -> bool:
    """Can the OpenAI adapter actually answer on this install?

    A FALLBACK THAT CANNOT WORK IS NOT A FALLBACK — it is a way to replace an actionable error
    with an unactionable one. `_UNAVAILABLE` includes "exited 1", so any hiccup from the CLI
    (codex printed `failed to refresh available models` and exited 1) sent the call to the
    OpenAI adapter, which on an install with no key raises

        IntegrationConfigurationError: OPENAI_API_KEY is not configured.

    and that is what the operator saw — about a subscription that was connected and working,
    while the real reason sat in a log nobody reads. Twice.
    """
    for attr in ("openai_api_key", "azure_openai_key"):
        if str(getattr(settings, attr, "") or "").strip():
            return True
    return False


def _chat_engine_name(value: str) -> str:
    key = (value or "").strip().lower()
    return _CHAT_ENGINE_ALIASES.get(key, key)


def make_chat_adapter(settings: Settings):
    """Pick the completion backend: a subscription CLI, else the OpenAI/Azure adapter."""
    from .openai_adapter import OpenAIAdapter

    engine = _chat_engine_name(getattr(settings, "llm_engine", "auto") or "auto")
    if engine == "claude_cli":
        return ClaudeCliAdapter(settings)
    if engine == "codex":
        from .codex_cli_adapter import CodexCliAdapter

        return CodexCliAdapter(settings)
    return OpenAIAdapter(settings)


def make_agent_chat_adapter(settings: Settings):
    """The backend for the CHAT agent specifically — the one an operator talks to.

    It was on `gpt-5.2-codex` and nobody had decided that: `llm_engine` defaults to "auto",
    `make_chat_adapter` selects Claude only on the exact string "claude_cli", and so the one
    interface customers use ran on the fallback while the Claude subscription went to the
    coding pipeline. This makes the choice explicit and separately settable.
    """
    from .openai_adapter import OpenAIAdapter

    engine = _chat_engine_name(getattr(settings, "chat_llm_engine", "") or "")
    if not engine:
        return make_chat_adapter(settings)          # inherit — local dev, CI
    model = (getattr(settings, "chat_model", "") or "").strip() or None
    if engine == "codex":
        # Codex reached the coding pipeline long before it could answer a question, so a
        # `codex` lock moved builds and left chat on whatever OPENAI_* was configured. An
        # operator who sets one lock believes they have moved everything.
        from .codex_cli_adapter import make_codex_chat_adapter

        return make_codex_chat_adapter(settings, model=model)
    if engine != "claude_cli":
        return OpenAIAdapter(settings)
    claude = ClaudeCliAdapter(settings, model=model)
    if not openai_fallback_usable(settings):
        # Alone, deliberately: with nothing behind it, the CLI's own error reaches the caller
        # — "not logged in", "usage limit", "exited 1 …" — each of which names its own fix.
        return claude
    return FallingBackAdapter(claude, OpenAIAdapter(settings))
