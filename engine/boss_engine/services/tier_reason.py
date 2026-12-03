"""WHY A CARD NEEDS TWO PEOPLE, IN FACTS (video 2, practice run 8).

The production card of "Onboard a config file" said "Needs 2 approvers (not the requester)" and
nothing else: right for a payments gateway's production config, but a person could not tell what
made it tier 3, so it read as "a tier-3 card needs two people". The tier of a workflow gate is
its capability's (promote_config is 3), and the card now says what that means for THIS run, from
what BOSS holds:

  * WHAT IT DOES AND WHERE: the step's capability, the environment it ships to, the files;
  * WHAT THE FILES DECLARE about their data: a classification, personal or payment data fields
    (keys such as `data_classification`, `pii_fields`, `pci`), read from the file the run
    started from — the same bytes production gets.

`reason(...)` is pure; `for_gate(...)` reads the run's records. The card shows it beside the
two-person rule (separation_of_duties.with_progress).
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping, Optional

#: A top-level key whose name says what kind of data the file handles.
_DATA_KEY = re.compile(r"(?i)(classification|sensitivity|pii|phi|pci|personal_data|"
                       r"cardholder|payment_data)")
_ACTIONS = {
    "promote_config": "promotes the configuration staging passed",
    "config_deploy": "deploys configuration",
    "rollback_config": "rolls configuration back",
    "deploy": "deploys the app",
    "redeploy": "redeploys the app",
    "release_approval": "releases the app",
}


def _show(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value[:4]) + (" …" if len(value) > 4 else "")
    return str(value)


def data_declarations(text: Optional[str], path: str = "") -> list[str]:
    """`key: value` for each top-level key of the file that declares its data's sensitivity."""
    if not text:
        return []
    try:
        from .input_fidelity import parse

        data = parse(text, path or "file.yaml")
    except Exception:  # noqa: BLE001 — not structured: nothing declared
        return []
    if not isinstance(data, Mapping):
        return []
    return [f"{k}: {_show(v)}" for k, v in data.items()
            if _DATA_KEY.search(str(k)) and v not in (None, "", [], {}, False)]


def reason(*, tier: int, capability: str, environment: Optional[str],
           files: Iterable[str] = (), declarations: Iterable[str] = ()) -> str:
    """"Tier 3: it promotes the configuration staging passed (config/tenants/x.yaml) to
    production, and the file declares data_classification: pii." — or "" below tier 3."""
    if int(tier or 0) < 3:
        return ""
    action = _ACTIONS.get(capability, f"runs {capability.replace('_', ' ')}")
    names = [f for f in files if f]
    what = action + (f" ({', '.join(names[:3])})" if names else "")
    where = f" to {environment}" if environment else ""
    decl = list(declarations)
    tail = f", and the file declares {'; '.join(decl)}" if decl else ""
    return f"Tier 3: it {what}{where}{tail}."


def _obj(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return dict(value) if isinstance(value, Mapping) else {}


def for_gate(connection: Any, *, run_id: str, run_input: Mapping[str, Any], tier: int,
             capability: str, environment: Optional[str]) -> str:
    """The reason for a gate of `run_id`, from the run's input and its steps' records. Never
    raises: a reason that cannot be read in full says what it can."""
    if int(tier or 0) < 3:
        return ""
    files: list[str] = []
    target = str(run_input.get("target_path") or "")
    if target:
        files.append(target)
    try:
        from sqlalchemy import text

        with connection.begin_nested():
            rows = connection.execute(text(
                "SELECT output FROM workflow_step_runs WHERE workflow_run_id = :r "
                "AND status = 'succeeded' AND output->>'capability' IN "
                "('config_deploy', 'deploy') ORDER BY completed_at DESC NULLS LAST LIMIT 3"),
                {"r": run_id}).mappings().all()
        for row in rows:
            for f in _obj(row["output"]).get("files") or []:
                name = str(_obj(f).get("path") or "")
                if name and not any(x.endswith(name) for x in files):
                    files.append(name)
    except Exception:  # noqa: BLE001 — the files are a detail of the reason
        pass
    content = run_input.get("start_from_content")
    decl = data_declarations(content if isinstance(content, str) else None, target)
    return reason(tier=tier, capability=capability, environment=environment, files=files,
                  declarations=decl)
