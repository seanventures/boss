"""OPTIONAL model-assisted refinement of parsed obligations (off by default, zero spend unless used).

The scripted parser already classifies every obligation. A refiner may improve three fields (type,
applies_to, data_classes) for the ones the rules read poorly; it can never change the text, the key
or the status, and an answer outside the allowed values is ignored. The model is reached only
through ``ask`` (a callable ``prompt -> str``); ``engine_ask`` builds one on the existing engine
seam (``engine_contract.run_verdict``, the same path ``rulebook_extract`` uses), so spend and
attribution follow the existing governed path. Tests pass a fake ``ask``.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Sequence

from .model import OBLIGATION_TYPES, Obligation
from .parse import DATA_CLASS_WORDS

BATCH = 20


def _prompt(batch: Sequence[Obligation]) -> str:
    rows = [{"key": o.key, "text": o.text, "type": o.type, "applies_to": o.applies_to,
             "data_classes": o.data_classes} for o in batch]
    return (
        "You are checking how obligations of a financial rulebook were classified by a script. "
        f"Allowed types: {', '.join(OBLIGATION_TYPES)}. Allowed data classes: "
        f"{', '.join(sorted(DATA_CLASS_WORDS))}. For each obligation return only the fields that "
        "are WRONG, as a JSON object keyed by obligation key, each value holding any of "
        '"type", "applies_to" (list of short phrases from the text), "data_classes". '
        "Never change the text. Answer with JSON only.\n\n" + json.dumps(rows))


def make_refiner(ask: Callable[[str], str]) -> Callable[[Sequence[Obligation]], list[Obligation]]:
    def refine(obligations: Sequence[Obligation]) -> list[Obligation]:
        obligations = list(obligations)
        for start in range(0, len(obligations), BATCH):
            batch = obligations[start:start + BATCH]
            raw = ask(_prompt(batch)) or ""
            m = re.search(r"\{.*\}", raw, re.S)
            try:
                answer = json.loads(m.group(0)) if m else {}
            except ValueError:
                answer = {}
            if not isinstance(answer, dict):
                continue
            for o in batch:
                fix = answer.get(o.key)
                if not isinstance(fix, dict):
                    continue
                if fix.get("type") in OBLIGATION_TYPES:
                    o.type = fix["type"]
                if isinstance(fix.get("applies_to"), list):
                    o.applies_to = [str(x).strip().lower() for x in fix["applies_to"]
                                    if str(x).strip() and str(x).strip().lower() in o.text.lower()][:8] or o.applies_to
                if isinstance(fix.get("data_classes"), list):
                    o.data_classes = sorted({str(x) for x in fix["data_classes"]} & set(DATA_CLASS_WORDS))
        return obligations

    return refine


def engine_ask(connection: Any, settings: Any, project_id: str) -> Callable[[str], str]:
    """An ``ask`` over the existing governed role-agent path (spends against the knowledge budget)."""
    from ..engine_contract import run_verdict
    from ..knowledge import banking_regulatory_pipeline as shared

    agent, _engine = shared._role_agent(connection, settings, project_id)

    def ask(prompt: str) -> str:
        result = run_verdict(agent, prompt, max_turns=shared.MAX_TURNS, temp_prefix="boss-obligations-") or {}
        return str(result.get("summary") or "")

    return ask
