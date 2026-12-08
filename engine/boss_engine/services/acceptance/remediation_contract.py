"""A CONFIG REMEDIATION IS ALWAYS HELD TO A CONTRACT (video 2, practice run 8).

"Onboard a config file" reached its Acceptance step on the laptop and the Acceptance Agent said
"no acceptance contract items to check" in one second. The contract only ever came from the
words of a run's brief (must-haves, a PRD's gating list, `acceptance_criteria`), and the start
form's brief for a config file is generic on purpose ("fix the file so the repository's own
checkers pass"): the onboarding checklist lived only in the form's EXAMPLE, so a person who
filled the form themselves started a run with nothing to hold it to. The test stacks always
passed the example's checklist, so they reached "met 7/7" and hid it.

What a config remediation must deliver is already known to BOSS, from records it keeps, without
any words from the person:

  * THE REPOSITORY'S CHECKER (`state.validation.validator`, read from `.boss/validators.yaml`):
    the delivered file passes it, and what its ruleset reserves for a person is listed for them;
  * THE RULESET'S P0 RULES (`state.validation.ruleset`): each holds in the delivered file;
  * THE CONTRACT TESTS the run ran on the environment (the `contract_test` step's cases, read
    from `.boss/contract_tests.yaml`): the deployed environment answers each one as it must;
  * THE PARTNER'S STATED INTENT (the file the run started from, as given): every security
    setting the partner sent — CORS origins and credentials, rate limits and size caps, secret
    references — is kept (or tightened where a finding's rule required it), never loosened.

So the Acceptance step adds these as the lineage's contract (`ensure`): frozen as version 1 when
the lineage has none, or added as a new version beside what the brief already listed. A run for
which none of them can be read still has no contract, and its verdict says "Couldn't check: no
contract" (report.verdict_banner), never a pass and never "Not accepted".
"""
from __future__ import annotations

import json
import logging
from typing import Any, Iterable, Mapping, Optional

_log = logging.getLogger(__name__)

#: The contract source kinds this module writes (contract.gather_sources' shape).
KIND_CHECKER = "checker"
KIND_CONTRACT_TESTS = "contract_tests"
KIND_PARTNER = "partner_file"
#: At most this many partner-intent items (one per security block of the file).
MAX_INTENT_ITEMS = 12
#: At most this many contract-test items (one per distinct method, path and answer).
MAX_CASE_ITEMS = 12


def _obj(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return dict(value) if isinstance(value, Mapping) else {}


# ── the items, from records (pure) ───────────────────────────────────────────────────────────

def checker_items(validation: Mapping[str, Any]) -> list[dict[str, str]]:
    """The repository's checker on the delivered file, then each enabled P0 rule of its
    ruleset. [] when the run recorded no checker."""
    validator = _obj(validation.get("validator"))
    vid = str(validator.get("id") or validator.get("name") or "").strip()
    target = str(validation.get("target") or "").strip()
    if not vid or not target:
        return []
    out = [{"source": "checker", "text": (
        f"`{target}` passes the repository's checker {vid}; any finding it still reports that "
        "the rules reserve for a person is listed for that person (none when the checker "
        "passes)")}]
    ruleset = _obj(validation.get("ruleset"))
    titles = {str(_obj(f.get("source")).get("rule_id") or ""): str(f.get("title") or "")
              for f in validation.get("findings") or [] if isinstance(f, Mapping)}
    for rule_id, rule in sorted((_obj(ruleset.get("rules"))).items()):
        rule = _obj(rule)
        if rule.get("enabled") is False or str(rule.get("severity") or "").upper() != "P0":
            continue
        title = titles.get(rule_id) or ""
        out.append({"source": "checker", "text": (
            f"`{target}` meets {vid}'s P0 rule `{rule_id}`" + (f" ({title})" if title else ""))})
    return out


def _case_path(case: Mapping[str, Any]) -> str:
    from urllib.parse import urlsplit

    path = str(case.get("path") or "")
    if not path and case.get("url"):
        parts = urlsplit(str(case["url"]))
        path = parts.path + (f"?{parts.query}" if parts.query else "")
    return path or "/"


def _expected(case: Mapping[str, Any]) -> Optional[Any]:
    for key in ("expect_status", "expected_status"):
        if case.get(key) is not None:
            return case[key]
    expect = case.get("expect")
    if isinstance(expect, Mapping) and expect.get("status") is not None:
        return expect["status"]
    # A case that passed answered what it had to: its status IS the expectation.
    if case.get("ok") is True and case.get("status") is not None:
        return case["status"]
    return None


def case_items(cases: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """One item per distinct (method, path, expected answer) of the contract tests: ten
    identical tokenless requests are one promise, not ten."""
    seen: set[tuple] = set()
    out: list[dict[str, str]] = []
    for case in cases or ():
        if not isinstance(case, Mapping):
            continue
        method = str(case.get("method") or "GET").upper()
        path = _case_path(case)
        want = _expected(case)
        if want is None:
            continue
        want = " or ".join(str(w) for w in want) if isinstance(want, (list, tuple)) else want
        key = (method, path, str(want))
        if key in seen:
            continue
        seen.add(key)
        if len(out) >= MAX_CASE_ITEMS:
            break
        out.append({"source": "contract_test", "text": (
            f"The deployed environment answers {method} {path} with {want} (contract test "
            f"`{case.get('name') or path}`)")})
    return out


def _label(path: tuple) -> str:
    out = ""
    for part in path:
        part = str(part)
        if "=" in part or part.startswith("#"):
            out += f"[{part}]"
        else:
            out += ("." if out else "") + part
    return out or "(top level)"


def _show(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(_show(v) for v in value) + "]"
    return str(value)


#: A route path segment that marks an operational surface (the rules' sensitive paths).
_SENSITIVE_SEGMENTS = frozenset({"admin", "internal", "debug"})


def _unsafe_cors(values: Mapping[str, Any]) -> bool:
    """A wildcard origin combined with credentials: what no rule lets a fix keep."""
    from ..security_loosening import _CREDENTIAL_FLAGS, _ORIGIN_KEYS, norm_key

    origins, creds = [], False
    for k, v in values.items():
        nk = norm_key(k)
        if nk in _ORIGIN_KEYS:
            origins += v if isinstance(v, list) else [v]
        elif nk in _CREDENTIAL_FLAGS:
            creds = creds or v is True or str(v).strip().lower() == "true"
    return creds and any(str(o).strip() == "*" for o in origins)


def _is_inline_secret(key: Any, value: Any) -> bool:
    from ..security_loosening import _SECRET_VALUE_KEYS, norm_key

    leaf = norm_key(key)
    return (bool(_SECRET_VALUE_KEYS.search(str(key)) or _SECRET_VALUE_KEYS.search(leaf))
            and not leaf.endswith("_ref") and isinstance(value, str) and bool(value.strip()))


def intent_items(input_text: Optional[str], path: str) -> list[dict[str, str]]:
    """The partner's security settings, one item per block, read from the file the run started
    from AS GIVEN: CORS (origins and credentials), limits (a rate-limit block, a size cap), each
    secret reference. [] when it does not parse.

    "KEPT AS SENT" ONLY FOR A SAFE VALUE (PR #446 review). A partner value the rules forbid — a
    wildcard origin with credentials, an inline secret, an admin route without authentication —
    is never an item that keeping it meets: its item says what the delivered file must hold
    instead, so a file that still carries it is a gap. A secret's value is never quoted."""
    from ..input_fidelity import parse
    from ..security_loosening import (_CREDENTIAL_FLAGS, _LIMIT_BLOCKS, _LIMIT_KEYS, _NONE_WORDS,
                                      _ORIGIN_KEYS, _flatten, norm_key)

    if not input_text:
        return []
    try:
        flat = _flatten(parse(input_text, path))
    except Exception:  # noqa: BLE001 — not structured data: no intent read from it
        return []
    cors: dict[tuple, dict[str, Any]] = {}
    limits: dict[tuple, list[str]] = {}
    refs: list[tuple[tuple, Any]] = []
    inline: list[tuple] = []
    open_routes: dict[tuple, str] = {}
    authed: set[tuple] = set()
    for key_path, value in flat.items():
        if not key_path:
            continue
        leaf = norm_key(key_path[-1])
        parents = [norm_key(p) for p in key_path[:-1]]
        if "auth" in parents:
            block = key_path[:parents.index("auth")]
            if leaf == "type" and str(value or "").strip().lower() in _NONE_WORDS:
                open_routes[block] = f"auth type `{value}`"
            else:
                authed.add(block)
        if leaf in _ORIGIN_KEYS or leaf in _CREDENTIAL_FLAGS:
            cors.setdefault(key_path[:-1], {})[str(key_path[-1])] = value
        elif parents and parents[-1] in _LIMIT_BLOCKS:
            limits.setdefault(key_path[:-1], []).append(f"{key_path[-1]} {_show(value)}")
        elif leaf in _LIMIT_KEYS:
            limits.setdefault(key_path, []).append(f"{key_path[-1]} {_show(value)}")
        elif leaf.endswith("_ref") and isinstance(value, str) and value.strip() \
                and "[secret]" not in value.lower():
            refs.append((key_path, value))
        elif _is_inline_secret(key_path[-1], value):
            inline.append(key_path)
    # A sensitive route (an /admin, /internal or /debug path) the partner sent without auth.
    for key_path in flat:
        for k, part in enumerate(key_path):
            route = key_path[:k + 1]
            p = str(part).split("=", 1)[-1] if str(part).startswith("path=") else ""
            segs = {x.lower() for x in p.split("/") if x}
            if segs & _SENSITIVE_SEGMENTS and route not in authed and route not in open_routes:
                open_routes[route] = "no auth"
    out: list[dict[str, str]] = []
    # Each item names the FILE it is about: it is checked by reading the delivered file, never
    # by requesting a route it quotes.
    where = f"`{path}`" if path else "The delivered file"
    for block, values in cors.items():
        said = "; ".join(f"{k}: {_show(v)}" for k, v in values.items())
        if _unsafe_cors(values):
            out.append({"source": "partner_file", "text": (
                f"{where} does not combine a wildcard CORS origin with credentials at "
                f"`{_label(block)}` (the partner sent {said}: unsafe, so it must not be kept "
                "as sent)")})
        else:
            out.append({"source": "partner_file", "text": (
                f"{where} keeps the CORS settings the partner sent at `{_label(block)}` "
                f"({said}), or narrows them only where a checker rule required it; never "
                "widens them")})
    for block, said in limits.items():
        out.append({"source": "partner_file", "text": (
            f"{where} keeps the limit the partner sent at `{_label(block)}` "
            f"({', '.join(said)}); never raised or removed")})
    for key_path, value in refs:
        out.append({"source": "partner_file", "text": (
            f"{where} keeps `{_label(key_path)}` a secret reference (`{value}`), never an "
            "inline value")})
    for key_path in inline:
        out.append({"source": "partner_file", "text": (
            f"{where} has no inline secret at `{_label(key_path)}` (the partner sent one inline: "
            "it is removed or replaced by a secret reference, never kept as sent)")})
    for route, how in open_routes.items():
        out.append({"source": "partner_file", "text": (
            f"{where} publishes no unauthenticated sensitive route at `{_label(route)}` (the "
            f"partner sent it with {how}: it requires authentication or is left out, never kept "
            "as sent)")})
    return out[:MAX_INTENT_ITEMS]


def sources(*, validation: Mapping[str, Any], cases: Iterable[Mapping[str, Any]],
            input_text: Optional[str], input_path: str) -> list[dict[str, Any]]:
    """The contract sources ({kind, ref, url, items}) of a config remediation, in the order a
    person checks one: the checker, the contract tests, the partner's own settings."""
    validator = _obj(validation.get("validator"))
    vid = str(validator.get("id") or validator.get("name") or "checker")
    out: list[dict[str, Any]] = []
    for kind, ref, items in (
            (KIND_CHECKER, vid, checker_items(validation)),
            (KIND_CONTRACT_TESTS, "contract tests", case_items(cases)),
            (KIND_PARTNER, input_path or "the partner's file", intent_items(input_text,
                                                                              input_path))):
        if items:
            out.append({"kind": kind, "ref": ref, "url": None, "items": items})
    return out


# ── reading the records (database) ───────────────────────────────────────────────────────────

def _remediation_of(connection: Any, *, project_id: str, run_id: str, lineage: str,
                    own_spec: Mapping[str, Any]) -> tuple[dict, dict]:
    """(remediate spec, validation record) of the run, else of its lineage's first build."""
    from sqlalchemy import text

    rem = _obj(_obj(own_spec).get("remediate"))
    rows = connection.execute(text(
        "SELECT id, spec->'remediate' AS r, state->'validation' AS v FROM code_task_runs "
        "WHERE project_id = :p AND (id = :me OR id = :root OR finalize_ctx->>'root_run_id' = :root) "
        "ORDER BY (id = :me) DESC, created_at DESC"),
        {"p": project_id, "me": run_id, "root": lineage}).mappings().all()
    validation: dict = {}
    for row in rows:
        if not rem.get("input") and _obj(row["r"]).get("input"):
            rem = _obj(row["r"])
        if not validation and _obj(row["v"]).get("validator"):
            validation = _obj(row["v"])
    return rem, validation


def _cases_of(connection: Any, workflow_run_id: Optional[str]) -> list[dict]:
    """The cases the run's contract-test step ran (its newest completed attempt)."""
    if not workflow_run_id:
        return []
    from sqlalchemy import text

    # The output is read whole and its capability matched in Python: run data encryption seals
    # the column, so an in-SQL key read would match ciphertext (design §5).
    rows = connection.execute(text(
        "SELECT output FROM workflow_step_runs WHERE workflow_run_id = :w "
        "AND status = 'succeeded' "
        "ORDER BY completed_at DESC NULLS LAST, created_at DESC"),
        {"w": workflow_run_id}).mappings().all()
    out = next((o for o in (_obj(r["output"]) for r in rows)
                if o.get("capability") == "contract_test"), {})
    return [c for c in out.get("cases") or [] if isinstance(c, Mapping)]


def sources_for_run(connection: Any, *, project_id: str, run_id: Optional[str], lineage: str,
                    own_spec: Mapping[str, Any],
                    workflow_run_id: Optional[str]) -> list[dict[str, Any]]:
    """The run's remediation sources, or [] for a build that remediates no file."""
    rem, validation = _remediation_of(connection, project_id=project_id,
                                      run_id=str(run_id or lineage), lineage=lineage,
                                      own_spec=own_spec)
    if not rem.get("input") and not validation:
        return []
    path = str(rem.get("output") or rem.get("input") or validation.get("target") or "")
    # The file AS GIVEN: an upload is kept masked on the spec (secret values never stored).
    input_text = rem.get("content") if isinstance(rem.get("content"), str) else None
    return sources(validation=validation, cases=_cases_of(connection, workflow_run_id),
                   input_text=input_text, input_path=path)


def ensure(connection: Any, contract_row: Optional[Mapping[str, Any]], *, project_id: str,
           run_id: Optional[str], lineage: str, own_spec: Mapping[str, Any],
           workflow_run_id: Optional[str]) -> Optional[dict[str, Any]]:
    """The lineage's contract with the remediation's items in it: frozen with them when the
    lineage has none, else a new version adding the ones it lacks. Unchanged for a build that
    remediates no file, and when every item is already held. Never raises: the check runs on
    what the contract held before."""
    from . import contract as _contract

    try:
        with connection.begin_nested():
            found = sources_for_run(connection, project_id=project_id, run_id=run_id,
                                    lineage=lineage, own_spec=own_spec,
                                    workflow_run_id=workflow_run_id)
            if not found:
                return dict(contract_row) if contract_row else None
            for s in found:
                s["digest"] = _contract._digest([i["text"] for i in s["items"]])  # noqa: SLF001
            if contract_row is None:
                return _contract.freeze(connection, project_id=project_id, root_run_id=lineage,
                                        sources=found, workflow_run_id=workflow_run_id)
            cur = _contract._newest(connection, str(contract_row["id"]))  # noqa: SLF001
            have = {_contract._key(i["text"]) for i in cur["items"]}  # noqa: SLF001
            n = _contract._next_number(connection, lineage)  # noqa: SLF001
            joined: list[dict[str, Any]] = []
            for s in found:
                for it in s["items"]:
                    key = _contract._key(it["text"])  # noqa: SLF001
                    if not key or key in have:
                        continue
                    have.add(key)
                    origin = _contract._src(it["source"], s["kind"], s["ref"])  # noqa: SLF001
                    joined.append({"id": f"AC-{n}", "n": n, "text": it["text"], **origin,
                                   "sources": [origin], "priority": "must",
                                   "check_hint": None})
                    n += 1
            if not joined:
                return cur
            kinds = {str(s.get("kind")) for s in cur["sources"] if isinstance(s, Mapping)}
            rows = list(cur["sources"]) + _contract._source_rows(  # noqa: SLF001
                [s for s in found if s["kind"] not in kinds])
            return _contract._new_version(  # noqa: SLF001
                connection, cur, list(cur["items"]) + joined, sources=rows, actor="boss",
                reason="the remediation's checker, contract tests and the partner's own settings",
                added=[i["id"] for i in joined])
    except Exception:  # noqa: BLE001 — never fails the check
        _log.warning("acceptance: the remediation's contract items could not be read",
                     exc_info=True)
        return dict(contract_row) if contract_row else None
