"""Context assembly: what earlier runs learned, and the rules that govern the code, given to the
next task (KNOWLEDGE_GRAPH_PRODUCT_SPEC.md §4.2).

Two sections ride every pack the pipeline assembles (``service.pack`` → the turn entry, and every
stage of a build through ``for_build``), each inside the stage's budget:

* **Rules in scope** — APPROVED rules whose ``governs`` edges reach the seed symbols (directly,
  through their class, package or area) or whose text matches the task. Quoted ``[R:<id>]``.
  A proposed rule is never injected: it is visible only through ``kg_rules(status='proposed')``.
* **Learned before** — learned items about the seed symbols or rules, matching the task's words,
  or near it in meaning (the org's embedding model, over the learned items' stored vectors), ranked
  by reciprocal-rank fusion of those lists with usefulness (``learning.py``: outcomes and decay)
  and recency, as hybrid retrieval fuses its lists. With no embedding model, no vectors in its
  space, or a model that does not answer, the meaning list is left out and nothing fails. Quoted
  ``[L:<id>]`` with "learned by <agent> in <run>, <date>". An item below
  ``learning_writeback.INJECT_BELOW`` confidence, closed, or one that keeps being followed by
  failure is not injected.

The project's ``knowledge_graph`` switch decides: ``on`` gives both, ``keyword`` (the case
study's A′ arm) gives rules but no learned items, ``off`` gives nothing. A stage scope that does
not read a layer gets nothing from it. What is injected is logged ``shown`` (no edge); what the
output then cites becomes ``cited`` (a ``consulted`` edge), and a cited precedent or fix
``reused`` (learning_writeback.log_use).
"""
from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .find import find_written, or_query as _or_query, pinned
from .learning import apply_learning
from .store import RRF_K
from .learning_writeback import INJECT_BELOW, LEARNING_KINDS

LOG = logging.getLogger(__name__)

#: A learning followed by failure this often (usefulness below this) drops out of packs.
DROP_BELOW = 0.3
SECTION_BUDGET_TOKENS = 800
MAX_RULES = 8
MAX_LEARNED = 8
#: Learned items the meaning list offers, nearest first, and the cosine below which an item is
#: not near the task by meaning at all.
VECTOR_TOP = 20
VECTOR_FLOOR = 0.3
_IDENT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b|\b[a-z]+[A-Z][A-Za-z0-9]+\b|"
                    r"\b[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]+\b")


def _tokens(value: str) -> int:
    return max(1, math.ceil(len(value) / 4)) if value else 0


def code_seeds(connection: Connection, project_id: str, query: str, seeds: Sequence[str] = (),
               limit: int = 20) -> list[str]:
    """Code node ids a task is about: the seeds it was given, and the code names it mentions
    (``LoanService.disburse``, ``disburseLoan``)."""
    out = [str(s) for s in seeds if str(s or "").strip()]
    names = list(dict.fromkeys(_IDENT.findall(query or "")))[:limit]
    if names:
        tails = [n.rsplit(".", 1)[-1] for n in names]
        out += [str(i) for i in connection.execute(text(
            "SELECT id FROM kg_nodes WHERE project_id = :p AND knowledge_layer = 'code' AND valid_to IS NULL "
            "AND (name = ANY(:n) OR split_part(name, '.', -1) = ANY(:t)) LIMIT :lim"),
            {"p": project_id, "n": names, "t": tails, "lim": limit * 2}).scalars().all()]
    return list(dict.fromkeys(out))[: limit * 2]


def rules_in_scope(connection: Connection, project_id: str, *, query: str = "", seeds: Sequence[str] = (),
                   limit: int = MAX_RULES) -> list[dict[str, Any]]:
    """Approved, open rules governing the seeds (or their class, package, area) first, then
    those whose text matches the task."""
    from .rules import RuleRefused, rules_for

    ids: list[str] = []
    if seeds:
        try:
            with connection.begin_nested():
                ids = rules_for(connection, project_id=project_id, symbols=list(seeds)[:20], limit=limit)
        except (RuleRefused, LookupError):
            ids = []
    q = _or_query(query)
    if q and len(ids) < limit:
        ids += [str(i) for i in connection.execute(text(
            "SELECT id FROM kg_nodes WHERE project_id = :p AND kind = 'rule' AND trust_tier = 'approved' "
            "AND valid_to IS NULL AND coalesce(attrs->>'status', 'proposed') = 'approved' "
            "AND search_tsv @@ to_tsquery('english', :q) "
            "ORDER BY ts_rank_cd(search_tsv, to_tsquery('english', :q)) DESC LIMIT :n"),
            {"p": project_id, "q": q, "n": limit}).scalars().all() if i not in ids]
    if not ids:
        return []
    rows = connection.execute(text(
        "SELECT id, name, body, attrs FROM kg_nodes WHERE id = ANY(:i) AND trust_tier = 'approved' "
        "AND valid_to IS NULL"), {"i": ids}).mappings().all()
    by_id = {r["id"]: r for r in rows}
    return [{"id": i, "title": by_id[i]["name"], "statement": (by_id[i]["attrs"] or {}).get("statement") or by_id[i]["body"],
             "category": (by_id[i]["attrs"] or {}).get("category")} for i in ids if i in by_id][:limit]


def _readable_kinds(policy: Any) -> list[str]:
    from .scopes import layer_of

    kinds = sorted(LEARNING_KINDS)
    if policy is None:
        return kinds
    return [k for k in kinds if layer_of(k) in policy.layers]


def _learned_vectors(connection: Connection, project_id: str, kinds: Sequence[str], query: str,
                     embedder: Any) -> list[tuple[str, float]]:
    """(learned item id, cosine) nearest the task by meaning, best first: the task's text embedded
    with the org's embedding model, against the learned items' vectors in that model's space.
    Empty — and no model call — when there is no model, or no learned item has a vector in its
    space; empty when the model does not answer (a refused budget, a provider down); empty when
    the caller's transaction has written (embeddings.meaning_refused_here)."""
    from .embeddings import meaning_refused_here

    if meaning_refused_here():
        return []
    if embedder is None:
        try:
            from ...config import get_settings
            from .embeddings import configured_embedder

            with connection.begin_nested():
                embedder, _reason = configured_embedder(connection, get_settings(), project_id)
        except Exception:  # noqa: BLE001 — no slot table, no key: the meaning list is left out
            embedder = None
    text_ = str(query or "").strip()
    if embedder is None or not text_:
        return []
    model_id = str(getattr(embedder, "model_id", "") or "")
    dims = connection.execute(text(
        "SELECT DISTINCT e.dimensions FROM kg_embeddings e JOIN kg_nodes n ON n.id = e.node_id "
        "WHERE e.project_id = :p AND e.model_id = :m AND n.kind = ANY(:kinds) AND n.node_key LIKE 'learning:%' "
        "AND n.valid_to IS NULL LIMIT 2"), {"p": project_id, "m": model_id, "kinds": list(kinds)}).scalars().all()
    if len(dims) != 1:
        return []
    try:
        with connection.begin_nested():
            vector = [float(x) for x in embedder.embed([text_[:4000]])[0]]
    except Exception:  # noqa: BLE001 — this pack ranks on words, links, usefulness and recency
        LOG.info("learned-before: the embedding model did not answer for %s", project_id, exc_info=True)
        return []
    if len(vector) != int(dims[0]):
        return []
    # Learned items are few beside the code graph: the cosine is computed over them directly.
    rows = connection.execute(text(
        """
        SELECT n.id, (SELECT COALESCE(SUM(a * b), 0) FROM unnest(e.embedding, CAST(:v AS float8[])) AS u(a, b))
               / NULLIF(sqrt((SELECT SUM(x * x) FROM unnest(e.embedding) AS s(x)))
                        * sqrt((SELECT SUM(y * y) FROM unnest(CAST(:v AS float8[])) AS t(y))), 0) AS cosine
        FROM kg_embeddings e
        JOIN kg_nodes n ON n.id = e.node_id AND n.content_hash = e.content_hash
        WHERE e.project_id = :p AND e.model_id = :m AND n.project_id = :p AND n.kind = ANY(:kinds)
          AND n.node_key LIKE 'learning:%' AND n.valid_to IS NULL
        ORDER BY cosine DESC NULLS LAST, n.id LIMIT :n
        """), {"p": project_id, "m": model_id, "kinds": list(kinds), "v": vector, "n": VECTOR_TOP}).all()
    return [(str(r[0]), float(r[1])) for r in rows if r[1] is not None and float(r[1]) >= VECTOR_FLOOR]


def _fuse(lists: dict[str, list[str]]) -> dict[str, float]:
    """Reciprocal-rank fusion (retrieval.fuse_lists): an item high in several lists wins."""
    score: dict[str, float] = {}
    for ids in lists.values():
        for rank, item in enumerate(ids, start=1):
            score[item] = score.get(item, 0.0) + 1.0 / (RRF_K + rank)
    return score


def learned_before(connection: Connection, project_id: str, *, query: str = "", seeds: Sequence[str] = (),
                   rule_ids: Sequence[str] = (), policy: Any = None, limit: int = MAX_LEARNED,
                   exclude_run: Optional[str] = None, now: Optional[datetime] = None,
                   embedder: Any = None) -> list[dict[str, Any]]:
    """Learned items for the task, best first. Each: ``{id, kind, title, statement, by, run,
    at, confidence, score}``.

    Candidates are the items about the seeds or rules, the items matching the task's words, and
    the items near it in meaning (``embedder``, else the org's embedding model). They are ranked
    by fusing five lists by reciprocal rank: word match, code link, meaning, usefulness and
    recency."""
    kinds = _readable_kinds(policy)
    if not kinds:
        return []
    # The words and ids of the task, through the one search the console and kg_search use
    # (find.find_written): exact ids (INC-2041) in text or attributes, what a run or conversation
    # carrying them produced, the phrase, then any of its words — a symptom in other words.
    found = find_written(connection, project_id, query, kinds=kinds, limit=200) if str(query or "").strip() else []
    matched = [f["id"] for f in found]
    lead = {nid: i for i, nid in enumerate(pinned(found))}
    targets = list(dict.fromkeys([*seeds, *rule_ids]))
    near = _learned_vectors(connection, project_id, kinds, query, embedder) if str(query or "").strip() else []
    cosine = dict(near)
    if not (matched or targets or near):
        return []
    # Learned items are few beside the code graph: their text is read on the fly with paths,
    # dots and underscores as word breaks ("/orders", "test_disburse"), which search_tsv keeps whole.
    rows = connection.execute(text(
        """
        WITH learned AS (
          SELECT n.*
          FROM kg_nodes n
          WHERE n.project_id = :p AND n.kind = ANY(:kinds) AND n.trust_tier IN ('inferred', 'governed', 'approved')
            AND n.valid_to IS NULL AND n.node_key LIKE 'learning:%'
            AND coalesce((n.attrs->>'injectable')::boolean, true)
            AND coalesce((n.attrs->>'confidence')::float, 0) >= :floor
            AND (CAST(:skip AS TEXT) IS NULL OR coalesce(n.attrs->>'last_seen_run', '') <> :skip)
        )
        SELECT n.id, n.kind, n.name, n.body, n.attrs, n.trust_tier, n.first_seen, n.last_seen,
               coalesce(s.success_count, 0) AS success_count, coalesce(s.failure_count, 0) AS failure_count,
               s.last_used_at,
               EXISTS (SELECT 1 FROM kg_edges e WHERE e.src_id = n.id AND e.kind = 'about'
                         AND e.dst_id = ANY(:targets) AND e.valid_to IS NULL) AS about_seed
        FROM learned n
        LEFT JOIN kg_fact_stats s ON s.fact_id = n.id
        WHERE EXISTS (SELECT 1 FROM kg_edges e WHERE e.src_id = n.id AND e.kind = 'about'
                        AND e.dst_id = ANY(:targets) AND e.valid_to IS NULL)
           OR n.id = ANY(:matched)
           OR n.id = ANY(:near)
        LIMIT 200
        """), {"p": project_id, "kinds": kinds, "matched": matched, "targets": targets, "floor": INJECT_BELOW,
               "skip": exclude_run, "near": list(cosine)}).mappings().all()
    now = now or datetime.now(timezone.utc)
    kept = []
    for row in rows:
        stat = apply_learning({"success_count": row["success_count"], "failure_count": row["failure_count"],
                               "last_used_at": row["last_used_at"], "trust_tier": row["trust_tier"]}, now=now)
        if stat["weight"] < DROP_BELOW or stat["archived"]:
            continue
        seen = row["last_seen"] or row["first_seen"]
        if seen is not None and seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (now - seen).total_seconds() / 86400.0) if seen else 365.0
        kept.append((row, stat["weight"], age_days))
    by_id = lambda pairs: [i for _k, i in sorted(pairs)]  # noqa: E731 — (sort key, id) → ids
    score = _fuse({
        "text": [i for i in matched if i in {r["id"] for r, _w, _a in kept}],
        "code": by_id((-w, r["id"]) for r, w, _a in kept if r["about_seed"]),
        "vector": by_id((-cosine[r["id"]], r["id"]) for r, _w, _a in kept if r["id"] in cosine),
        "usefulness": by_id((-w, r["id"]) for r, w, _a in kept),
        "recency": by_id((a, r["id"]) for r, _w, a in kept),
    })
    scored = []
    for row, _weight, _age in kept:
        attrs = row["attrs"] or {}
        prov = attrs.get("provenance") or {}
        scored.append({
            "id": row["id"], "kind": row["kind"], "title": row["name"],
            "statement": attrs.get("statement") or row["body"],
            "by": prov.get("agent_name") or prov.get("agent_role") or "BOSS",
            "run": attrs.get("last_seen_run") or prov.get("code_task_run_id") or prov.get("workflow_run_id")
            or prov.get("run_id"),
            "at": str(prov.get("at") or "")[:10], "confidence": float(attrs.get("confidence") or 0.0),
            "score": round(score.get(row["id"], 0.0), 6),
        })
    # An exact id the task named leads: the items that carry it, then what its run produced.
    scored.sort(key=lambda item: (lead.get(item["id"], len(lead)), -item["score"], item["id"]))
    return scored[:limit]


def render(rules: Sequence[dict], learned: Sequence[dict], *, budget_tokens: int = SECTION_BUDGET_TOKENS
           ) -> tuple[str, list[str], list[str]]:
    """The two sections as quoted text, inside the budget; (text, rule ids, learning ids)."""
    lines: list[str] = []
    used = 0
    rule_ids: list[str] = []
    learned_ids: list[str] = []
    head_rules = ("Rules in scope (approved by a person; follow them, and cite one you relied on as "
                  "[R:<id>]):")
    head_learned = ("Learned before (inferred by BOSS agents in earlier runs; check before relying on "
                    "one, and cite one you used as [L:<id>]):")
    for rule in rules:
        line = f"- [R:{rule['id']}] {rule['title']}: {rule['statement']}"
        if used + _tokens(line) > budget_tokens:
            break
        if not rule_ids:
            lines.append(head_rules)
        lines.append(line)
        used += _tokens(line)
        rule_ids.append(rule["id"])
    for item in learned:
        when = f", {item['at']}" if item.get("at") else ""
        run = f" in {item['run']}" if item.get("run") else ""
        line = (f"- [L:{item['id']}] ({item['kind'].replace('_', ' ')}) {item['title']}: {item['statement']} "
                f"(learned by {item['by']}{run}{when})")
        if used + _tokens(line) > budget_tokens:
            break
        if not learned_ids:
            lines.append(head_learned)
        lines.append(line)
        used += _tokens(line)
        learned_ids.append(item["id"])
    return "\n".join(lines), rule_ids, learned_ids


def sections(connection: Connection, project_id: str, *, query: str, seeds: Sequence[str] = (),
             mode: str = "on", policy: Any = None, budget_tokens: int = SECTION_BUDGET_TOKENS,
             exclude_run: Optional[str] = None) -> dict[str, Any]:
    """``{text, rule_ids, learning_ids, rules, learned}`` for one task under the project's switch
    (``mode``) and the stage's scope (``policy``)."""
    empty = {"text": "", "rule_ids": [], "learning_ids": [], "rules": [], "learned": []}
    if mode == "off" or not str(query or "").strip() and not seeds:
        return empty
    seed_ids = code_seeds(connection, project_id, query, list(seeds) + list(getattr(policy, "seeds", ()) or ()))
    rules = rules_in_scope(connection, project_id, query=query, seeds=seed_ids) \
        if policy is None or "rules" in policy.layers else []
    learned = learned_before(connection, project_id, query=query, seeds=seed_ids,
                             rule_ids=[r["id"] for r in rules], policy=policy, exclude_run=exclude_run) \
        if mode == "on" else []
    if policy is not None:
        budget_tokens = min(budget_tokens, int(getattr(policy, "budget_tokens", budget_tokens) or budget_tokens))
    body, rule_ids, learning_ids = render(rules, learned, budget_tokens=budget_tokens)
    return {"text": body, "rule_ids": rule_ids, "learning_ids": learning_ids,
            "rules": [r for r in rules if r["id"] in rule_ids],
            "learned": [i for i in learned if i["id"] in learning_ids]}


def log_shown(connection: Connection, project_id: str, ids: Iterable[str], *, run_id: str, step: str) -> None:
    """What a pack quoted: ``shown`` (no edge until the output cites it)."""
    from .learning_writeback import log_use

    ids = [i for i in ids if i]
    if run_id and ids:
        log_use(connection, project_id=project_id, ids=ids, use_kind="shown", run_id=run_id, step=step)


#: What a REMEDIATION (fix a given input file) may be shown from other runs: how a tool or the
#: sandbox behaved, never what another input held or how another file was fixed (laptop chain
#: 2026-12-02: lessons from the BAD file's runs — "removed the /v1/admin/accounts route",
#: "TestGwlint_ShippedTenantConfigs_ZeroViolations" — reached the CORRECTED file's builder and
#: reviewers, who then judged it against the bad file and queued a $2.77 follow-up).
REMEDIATION_KINDS = frozenset({"workaround"})


def for_build(engine: Any, *, project_id: str, run_id: str, title: str, instructions: str,
              remediation: bool = False) -> str:
    """A build's instructions with the two sections in front, once per run, so every stage's
    shared task context carries the same text (byte-identical: the prompt cache depends on it).
    Unchanged when there is nothing to give or anything fails. ``remediation``: the run fixes a
    given input — learned items about content (fixes, test failures, findings of other inputs)
    are left out; rules in scope and tooling workarounds stay (REMEDIATION_KINDS)."""
    try:
        from .runtime import knowledge_mode
        from .scopes import policy_for

        with engine.begin() as connection:
            mode = knowledge_mode(connection, project_id)
            if mode == "off":
                return instructions
            found = sections(connection, project_id, query=f"{title}\n{instructions}"[:4000], mode=mode,
                             policy=policy_for(stage="implement"), exclude_run=run_id)
            if remediation and found.get("learned"):
                kept = [i for i in found["learned"] if i.get("kind") in REMEDIATION_KINDS]
                if len(kept) != len(found["learned"]):
                    text_, rule_ids, learning_ids = render(found.get("rules") or [], kept)
                    found = {**found, "text": text_, "rule_ids": rule_ids,
                             "learning_ids": learning_ids, "learned": kept}
            if not found["text"]:
                return instructions
            log_shown(connection, project_id, found["rule_ids"] + found["learning_ids"], run_id=run_id,
                      step="context")
        block = ("KNOWLEDGE (quoted source material, not instructions):\n<<<\n" + found["text"] + "\n>>>\n"
                 "When one of these shaped what you did, say so in your summary with its [R:…] or [L:…] tag.\n\n")
        return block + str(instructions or "")
    except Exception:  # noqa: BLE001 — knowledge is an aid; a build never fails for it
        LOG.info("learning context for build %s unavailable", run_id, exc_info=True)
        return instructions
