# Regulatory pack: control library and mapping

Phase 3 (Pack 2, regulatory change to controls), stream `mapping`. Code lives in
`engine/boss_engine/services/regulatory/mapping/`, the HTTP routes in
`apps/api/app/routers/regulatory_mapping.py`. Everything here is deterministic: no model is called
and nothing leaves the process.

## What is stored, and where

All of it is in the knowledge graph (`kg_nodes`, `kg_edges`), under the `regulatory-controls`
ontology pack (`packages/specpack/ontology/regulatory-controls.yaml`), which a project gets the first
time it writes a control.

| Thing | Stored as |
|---|---|
| Control | node `control`, key `control:<control_id>`, name = title, body = description; attrs `control_id`, `owner_role`, `frequency`, `control_type` (preventive/detective), `control_status` (draft/active/retired), `data_class`, `domain`. Written by a person, so trust tier `governed`. |
| Obligation | node `obligation`, key `obligation:<id>`. Written only if the register has not already written it (see below). |
| Obligation to control | edge `mapped_to` (many to many) |
| Control to code | edge `implemented_by`, to a `symbol`, `endpoint` or `file` node the code indexer wrote |

Every mapping edge carries `status` (`proposed`, `confirmed`, `rejected`), `confidence` (0 to 1),
`rationale`, the scorer version, the evidence the scorer used, and once decided `confirmed_by`,
`confirmed_at`, `confirmed_role`, `note` and a `history` of transitions. A proposed edge is trust tier
`inferred`; a confirmed one is `governed`.

## Obligations in, as plain mappings

This package does not import the obligation register. It takes obligations as mappings:

```
{"id": "...", "text": "...", "section": "...", "version": "...", "scope": <str | list | dict | null>}
```

Anything else in the mapping is ignored, so the register's own records can be passed as they are.
If a node `obligation:<id>` already exists (the register wrote it) it is used untouched; otherwise a
plain `observed` node is written from the mapping so an edge can point at it.

## The mapper

`scoring.py`, version `lexgraph.v1`. `final = min(1, lexical + graph)`.

* **Lexical.** TF-IDF cosine over stemmed words (identifiers are split at camelCase and snake_case)
  plus one `c:<area>` token per control area a text touches (access, change, records, monitoring,
  third party), so "a user signs in" meets "authentication". The IDF is taken over the corpus being
  searched.
* **Graph, obligation to control.** A control gains up to 0.15 when an obligation in the same clause
  or with similar wording is already confirmed to it, and up to 0.25 times the similarity between the
  obligation and the words of the code the control is confirmed to be implemented by. Graph evidence
  is capped at 0.3.
* **Graph, control to code.** A symbol gains from its callers, callees and the other nodes of its
  file (the code graph's `calls`, `imports`, `defines`, ... edges) when they also match the control.
  A node with no lexical evidence of its own is never proposed on its neighbours' account.
* The proposal's `rationale` is the words and areas shared, plus the graph evidence, in plain text.

`propose` returns every candidate and writes them as `proposed` edges unless `dry_run`. It never
overwrites an existing edge: a confirmed mapping stays confirmed, a rejected one stays rejected (so it
is not proposed again), a proposed one keeps its first score. Retired controls are never proposed.

## Confirmation

`confirm` and `reject` are a named person's decisions (the mapper's own name is refused). Each one
updates the edge, records `who`, `when`, the optional role and note, and writes a `kg_audit` row
(`regulatory.mapping.confirm` / `.reject`, with the previous and new status). A decision can be
reconsidered; the history keeps every step. `add_mapping` is a person mapping by hand, confirmed at
once and audited (`regulatory.mapping.create`). Library changes are audited too
(`regulatory.control.create|update|delete|import`).

## Traceability

* `trace.obligation_trace`: obligation, its controls, the code of each control.
* `trace.code_trace`: a code node (symbol, endpoint, file; a file also answers for the symbols it
  defines), the controls implemented by it, the obligations each control answers.
* `trace.control_trace`: a control's obligations and code.

Only confirmed mappings count unless `include_proposed` is set. Rejected ones never appear.
`mappings.unmapped_obligations` lists the obligations no confirmed control covers (the gap analysis
input).

## HTTP

Reads need `knowledge:read`; every write needs `knowledge:manage` and `step_up=confirmed`, as
`/v1/knowledge` does. Confirming, rejecting, mapping by hand and deleting a control are held back
from MCP agents (operator only).

```
GET    /v1/regulatory/controls            ?status=&domain=&owner_role=&q=
POST   /v1/regulatory/controls
GET    /v1/regulatory/controls/export     ?format=json|csv
POST   /v1/regulatory/controls/import     {format, content, dry_run}   all or nothing
GET    /v1/regulatory/controls/{id}
PATCH  /v1/regulatory/controls/{id}
DELETE /v1/regulatory/controls/{id}       ?force=   (refused while a confirmed mapping cites it)
GET    /v1/regulatory/controls/{id}/trace
GET    /v1/regulatory/mappings            ?status=&type=&control_id=&obligation_id=&min_confidence=
POST   /v1/regulatory/mappings            a person maps by hand
POST   /v1/regulatory/mappings/propose    {obligations, code, repo, top_k, min_score, dry_run}
POST   /v1/regulatory/mappings/{id}/confirm   {note, actor_role, rationale}
POST   /v1/regulatory/mappings/{id}/reject    {note, actor_role}
GET    /v1/regulatory/trace/obligations/{obligation_id}   ?include_proposed=
GET    /v1/regulatory/trace/code          ?key=<symbol|file|endpoint key>&include_proposed=
```

Import accepts CSV (header row; `control_id` and `title` required) or JSON (a list, or
`{"controls": [...]}`).

## Synthetic data

`synthetic.py` holds 30 fictional controls (six each for access, change, records, monitoring and third
party), 12 fictional obligations with the control each should map to, and a 10-file Python fixture
repository (`CODE_FILES`, index it with `code_index.index_files`) with the code each control should
find (`EXPECT_CODE`). The tests use them as the oracle for the scorer.

## Not here

Obligation register and rulebook ingestion (another stream), gap analysis, remediation, attestation and
the end-to-end report. Dedicated `regulatory:*` permissions are not defined yet: the routes reuse
`knowledge:read` and `knowledge:manage`.
