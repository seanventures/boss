"""The Control Assessor: does a mapped control still meet a new or changed obligation?

This is the one place gap analysis needs judgement, and it is made by a governed role agent
(``control_assessor``, ``packages/specpack/skills/reg_change/roles/control_assessor.md``) through
the same path every KG role call takes (``knowledge.banking_regulatory_pipeline._role_agent``,
``engine_contract.run_verdict``, ``rule_scan.Governor`` for the spend). Model-agnostic: the
project's configured review engine answers, whichever it is.

What the CODE decides, never the agent (so the gap list is deterministic and auditable):

  * facts first: an implementation the code graph says is gone makes the control ``impacted``
    without asking anyone (``implementation_missing``);
  * the agent's answer is held to the text: ``obligation_quote`` must be printed in the
    obligation as it reads now, and a ``satisfied`` verdict needs a ``control_quote`` printed in
    the control. An answer that fails either is recorded, and the control is held ``impacted``
    (``cannot_verify``) — an unverifiable "satisfied" is never a satisfied control;
  * an unreadable answer, a refused budget or an engine error is ``impacted`` with the reason, and
    nothing is invented;
  * every verdict carries its evidence, its reasoning and who judged it (role, engine, the prompt
    and reply digests), so an auditor can replay it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ..knowledge import banking_regulatory_pipeline as _shared
from .model import Control, Implementation, Obligation, digest, normalized_text

ROLE = "control_assessor"
STAGE = "reg_change_assessment"
VERDICTS = ("satisfied", "impacted")
MAX_TURNS = 4
CALL_ESTIMATE_USD_MICROS = 150_000

# The governed agent path shared with the KG role capabilities — module attributes, so a test
# swaps `_role_agent` here exactly as the rulebook tests do there.
_role_agent = _shared._role_agent
_attributed = _shared._attributed
_parse_judgement = _shared._parse_judgement
_MARK_OPEN = _shared._MARK_OPEN
_MARK_CLOSE = _shared._MARK_CLOSE


def _governor(connection: Optional[Connection], settings: Any, project_id: str, *, engine: str,
              ref: str) -> Any:
    """The spend governor every KG role call takes (reserve, settle, fail; category knowledge)."""
    from ..knowledge.rule_scan import Governor

    return Governor(connection, settings, project_id, engine=engine, ref=ref)


def role_prompt() -> str:
    path = (Path(__file__).resolve().parents[4] / "packages" / "specpack" / "skills"
            / "reg_change" / "roles" / "control_assessor.md")
    return path.read_text(encoding="utf-8")


@dataclass
class Judgement:
    verdict: str                      # satisfied | impacted
    reasoning: str
    evidence: list[dict[str, Any]]
    judged_by: dict[str, Any]
    change_brief: str = ""
    affected: list[str] = field(default_factory=list)
    cost_usd_micros: int = 0


def _found(quote: str, *texts: str) -> bool:
    q = normalized_text(quote).lower().strip(" .\"'")
    return len(q) >= 8 and any(q in normalized_text(t).lower() for t in texts)


# ── What the code graph knows about an implementation (a tool, read before any judgement) ───

def implementation_facts(connection: Optional[Connection], project_id: str,
                         impl: Implementation) -> dict[str, Any]:
    """{repo, path, symbol, indexed, present, symbols}: `indexed` says the project has a code
    index of this repository at all (None when the code graph could not be read); `present`
    whether the path is a live file node in it (None when not indexed)."""
    fact: dict[str, Any] = {**impl.as_dict(), "indexed": None, "present": None, "symbols": []}
    if connection is None or not impl.repo or impl.kind != "code":
        return fact
    names = sorted({impl.repo, impl.repo.rsplit("/", 1)[-1]})
    try:
        with connection.begin_nested():
            indexed = connection.execute(text(
                "SELECT 1 FROM kg_nodes WHERE project_id = :p AND kind = 'file' "
                "AND source = 'code_index' AND repo = ANY(:r) AND valid_to IS NULL LIMIT 1"),
                {"p": project_id, "r": names}).first() is not None
            fact["indexed"] = indexed
            if indexed and impl.path:
                fact["present"] = connection.execute(text(
                    "SELECT 1 FROM kg_nodes WHERE project_id = :p AND kind = 'file' "
                    "AND source = 'code_index' AND repo = ANY(:r) AND path = :f "
                    "AND valid_to IS NULL LIMIT 1"),
                    {"p": project_id, "r": names, "f": impl.path}).first() is not None
                fact["symbols"] = [str(r[0]) for r in connection.execute(text(
                    "SELECT name FROM kg_nodes WHERE project_id = :p AND kind = 'symbol' "
                    "AND repo = ANY(:r) AND path = :f AND valid_to IS NULL "
                    "ORDER BY name LIMIT 20"), {"p": project_id, "r": names, "f": impl.path})]
    except Exception:  # noqa: BLE001 — an unreadable code graph is "unknown", never "absent"
        fact["indexed"] = fact["present"] = None
    return fact


def situation(obligation: Obligation, previous: Optional[Obligation], control: Control,
              facts: Sequence[Mapping[str, Any]]) -> str:
    lines = ["OBLIGATION (as it reads NOW)",
             f"  id: {obligation.id}   citation: {obligation.citation or '-'}   "
             f"severity: {obligation.severity}",
             f"  title: {obligation.title}",
             f"  text: {obligation.text}"]
    if obligation.attrs:
        lines.append(f"  fields: {dict(obligation.attrs)}")
    if previous is not None:
        lines += ["", "THE SAME OBLIGATION BEFORE THIS CHANGE",
                  f"  severity: {previous.severity}", f"  text: {previous.text}"]
        if previous.attrs:
            lines.append(f"  fields: {dict(previous.attrs)}")
    else:
        lines += ["", "This obligation is NEW in this version of the rulebook."]
    lines += ["", "CONTROL (mapped to this obligation)",
              f"  id: {control.id}   owner: {control.owner or '-'}   "
              f"category: {control.category or '-'}",
              f"  title: {control.title}", f"  description: {control.description}", "",
              "WHERE IT IS IMPLEMENTED (from BOSS's code graph)"]
    if not facts:
        lines.append("  (no implementation is recorded for this control)")
    for f in facts:
        where = f"{f.get('repo')}:{f.get('path')}" + (f"#{f['symbol']}" if f.get("symbol") else "")
        state = ("not indexed" if not f.get("indexed") else
                 "present" if f.get("present") else "NOT FOUND")
        syms = f"; symbols: {', '.join(f['symbols'][:10])}" if f.get("symbols") else ""
        lines.append(f"  - {where} ({f.get('kind')}, {state}{syms})")
    return "\n".join(lines)


def _base_evidence(obligation: Obligation, version: str, previous: Optional[Obligation],
                   control: Control, facts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    ev: list[dict[str, Any]] = [{"type": "obligation", "id": obligation.id, "version": version,
                                 "citation": obligation.citation,
                                 "fingerprint": obligation.fingerprint()}]
    if previous is not None:
        ev.append({"type": "obligation_change", "id": obligation.id,
                   "from_fingerprint": previous.fingerprint(),
                   "to_fingerprint": obligation.fingerprint(),
                   "previous_text": previous.text, "text": obligation.text})
    ev.append({"type": "control", "id": control.id, "title": control.title})
    for f in facts:
        ev.append({"type": "implementation", "repo": f.get("repo"), "path": f.get("path"),
                   "symbol": f.get("symbol") or "", "indexed": f.get("indexed"),
                   "present": f.get("present")})
    return ev


class AgentAssessor:
    """Judges (obligation, control) pairs for one analysis, within one budget."""

    def __init__(self, connection: Optional[Connection], settings: Any, project_id: str, *,
                 ref: str, budget_usd_micros: int, run_id: str = ""):
        self.connection = connection
        self.settings = settings
        self.project_id = project_id
        self.ref = ref
        self.budget = max(0, int(budget_usd_micros))
        self.run_id = run_id
        self.spent = 0
        self.calls = 0
        self._agent: Any = None
        self._engine = ""
        self._governor: Any = None

    def _ready(self) -> None:
        if self._agent is not None:
            return
        self._agent, self._engine = _role_agent(self.connection, self.settings, self.project_id)
        self._governor = _governor(self.connection, self.settings, self.project_id,
                                   engine=self._engine, ref=self.ref)

    def assess(self, obligation: Obligation, version: str, previous: Optional[Obligation],
               control: Control) -> Judgement:
        facts = [implementation_facts(self.connection, self.project_id, i)
                 for i in control.implementations]
        evidence = _base_evidence(obligation, version, previous, control, facts)
        gone = [f for f in facts if f.get("indexed") and f.get("present") is False]
        if gone:
            where = ", ".join(f"{f['repo']}:{f['path']}" for f in gone)
            return Judgement(
                "impacted", f"The code graph no longer has {where}, where {control.id} is "
                "recorded as implemented: the implementation is affected, so the control must be "
                "re-established before it can meet the obligation.", evidence,
                {"kind": "rule", "rule": "implementation_missing"},
                change_brief=f"Re-implement {control.id} ({control.title}); its recorded "
                             f"implementation {where} is gone.",
                affected=[str(f["path"]) for f in gone])
        return self._ask(obligation, previous, control, facts, evidence)

    def _held(self, reason: str, why: str, evidence: list[dict[str, Any]],
              judged_by: dict[str, Any], control: Control, obligation: Obligation) -> Judgement:
        return Judgement("impacted", why, evidence, {**judged_by, "held": reason},
                         change_brief=(f"Review {control.id} ({control.title}) against the new "
                                       f"wording of {obligation.id} and change it to meet it."))

    def _ask(self, obligation: Obligation, previous: Optional[Obligation], control: Control,
             facts: Sequence[Mapping[str, Any]], evidence: list[dict[str, Any]]) -> Judgement:
        from ..engine_contract import run_verdict
        from ..knowledge.rule_scan import BudgetRefused

        prompt = f"{role_prompt()}\n\n{situation(obligation, previous, control, facts)}"
        judged_by: dict[str, Any] = {"kind": "agent", "role": ROLE,
                                     "prompt_digest": digest(prompt)}
        try:
            self._ready()
        except Exception as error:  # noqa: BLE001 — no agent: held, said why
            return self._held("no_agent", f"No assessor could be started ({type(error).__name__})"
                              "; the control is held as impacted until it is assessed.",
                              evidence, judged_by, control, obligation)
        judged_by["engine"] = self._engine
        estimate = int(getattr(self._governor, "estimate_usd_micros", CALL_ESTIMATE_USD_MICROS))
        if self.spent + estimate > self.budget:
            return self._held("budget", "Not assessed: the analysis budget is spent; the control "
                              "is held as impacted until it is assessed.", evidence, judged_by,
                              control, obligation)
        try:
            held = self._governor.reserve()
        except BudgetRefused as refused:
            return self._held("budget", f"Not assessed: {refused}", evidence, judged_by,
                              control, obligation)
        try:
            with _attributed(self.connection, self.project_id, self.run_id, STAGE, ROLE):
                result = run_verdict(self._agent, prompt, max_turns=MAX_TURNS,
                                     temp_prefix="boss-reg-change-") or {}
        except Exception as error:  # noqa: BLE001 — the engine failed: held, said why
            self._governor.fail(held, error)
            return self._held("engine_error", f"The assessor's engine failed "
                              f"({type(error).__name__}); held as impacted.", evidence,
                              judged_by, control, obligation)
        self.calls += 1
        usage = dict(result.get("usage") or {}) if isinstance(result.get("usage"), Mapping) else {}
        if result.get("model") and not usage.get("model"):
            usage["model"] = result["model"]
        if not result.get("cost_unreported") and result.get("cost_usd_micros") is not None:
            usage["cost_usd_micros"] = int(result.get("cost_usd_micros") or 0)
        settled = int(self._governor.settle(held, usage) or 0)
        cost = settled or (estimate if result.get("cost_unreported") else 0)
        self.spent += cost
        reply = str(result.get("summary") or "")
        judged_by.update({"reply_digest": digest(reply), "model": usage.get("model") or "",
                          "transport": result.get("transport") or ""})
        parsed = _parse_judgement(reply)
        out = self._verify(parsed, obligation, control, facts, evidence, judged_by)
        out.cost_usd_micros = cost
        return out

    def _verify(self, parsed: Optional[Mapping[str, Any]], obligation: Obligation,
                control: Control, facts: Sequence[Mapping[str, Any]],
                evidence: list[dict[str, Any]], judged_by: dict[str, Any]) -> Judgement:
        if not isinstance(parsed, Mapping):
            return self._held("unreadable", "The assessor's answer could not be read; the "
                              "control is held as impacted.", evidence, judged_by, control,
                              obligation)
        verdict = str(parsed.get("verdict") or "").strip().lower()
        reasoning = " ".join(str(parsed.get("reasoning") or "").split())[:1500]
        ob_quote = " ".join(str(parsed.get("obligation_quote") or "").split())[:600]
        ct_quote = " ".join(str(parsed.get("control_quote") or "").split())[:600]
        paths = {str(f.get("path")) for f in facts}
        affected = sorted({str(p) for p in (parsed.get("affected") or [])
                           if isinstance(p, str) and p in paths})
        brief = " ".join(str(parsed.get("change_brief") or "").split())[:800]
        cited = list(evidence)
        if ob_quote:
            cited.append({"type": "quote", "of": "obligation", "id": obligation.id,
                          "text": ob_quote, "verified": _found(ob_quote, obligation.text)})
        if ct_quote:
            cited.append({"type": "quote", "of": "control", "id": control.id, "text": ct_quote,
                          "verified": _found(ct_quote, control.description, control.title)})
        judged_by = {**judged_by, "verdict_given": verdict}
        if verdict not in VERDICTS:
            return self._held("unreadable", f"The assessor answered {verdict or 'nothing'!r}, "
                              "not satisfied or impacted; held as impacted.", cited, judged_by,
                              control, obligation)
        if not ob_quote or not _found(ob_quote, obligation.text):
            return self._held("cannot_verify", "The assessor's quote of the obligation is not "
                              "printed in it, so its verdict cannot be verified; held as "
                              f"impacted. It said: {reasoning}", cited, judged_by, control,
                              obligation)
        if verdict == "satisfied" and not _found(ct_quote, control.description, control.title):
            return self._held("cannot_verify", "The assessor called the control satisfied "
                              "without quoting the words of the control that meet the "
                              f"obligation; held as impacted. It said: {reasoning}", cited,
                              judged_by, control, obligation)
        return Judgement(verdict, reasoning or "(no reasoning given)", cited, judged_by,
                         change_brief="" if verdict == "satisfied" else brief,
                         affected=[] if verdict == "satisfied" else affected)


def scripted_reply(prompt: str) -> str:
    """A deterministic stand-in judge for the scripted engine and the tests: `impacted` when
    the obligation's new text carries a number the control's description does not, else
    `satisfied` — quoting the text both times, so BOSS's whole path (quotes held to the text,
    evidence, the gap list) runs for free. It is a stand-in, never a judgement of real text."""
    import json
    import re

    def field_of(section: str, name: str) -> str:
        block = prompt.split(section, 1)[1] if section in prompt else ""
        m = re.search(rf"^\s+{name}: (.*)$", block, re.M)
        return m.group(1).strip() if m else ""

    ob_text = field_of("OBLIGATION (as it reads NOW)", "text")
    ct_text = field_of("CONTROL (mapped to this obligation)", "description")
    paths = re.findall(r"^\s+- [^:]+:(\S+?)(?:#\S+)? \(", prompt, re.M)
    missing = [n for n in re.findall(r"\d+(?:\.\d+)?", ob_text) if n not in ct_text]
    if missing:
        sentence = next((s for s in re.split(r"(?<=\.)\s+", ob_text) if missing[0] in s), ob_text)
        answer = {"verdict": "impacted",
                  "reasoning": f"The obligation now requires {missing[0]}, which the control "
                               "does not state.",
                  "obligation_quote": sentence[:300], "control_quote": ct_text[:120],
                  "affected": paths[:1],
                  "change_brief": f"Change the control to meet: {sentence[:200]}"}
    else:
        answer = {"verdict": "satisfied",
                  "reasoning": "Every figure the obligation states is already in the control.",
                  "obligation_quote": ob_text[:300], "control_quote": ct_text[:200],
                  "affected": [], "change_brief": ""}
    return f"{_MARK_OPEN}\n{json.dumps(answer)}\n{_MARK_CLOSE}"
