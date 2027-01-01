# Obligation register (Phase 3, stream `obligations`)

A rulebook goes in as a PDF, HTML or text file. Its duties come out as **obligations** held in the
knowledge graph (KG), versioned, so a new version of the rulebook shows what was added, changed and
removed. Everything here is scripted: no model, no network, no spend. A model-assisted pass is
optional (see the end).

All sample data is synthetic: a fictional regulator, invented text.

## The obligation model

| Field | Meaning |
|---|---|
| `id` | KG node id of this obligation in this version |
| `key` | The paragraph number the rulebook prints (`2.1`), else `section#n`. Stable across versions, so it is what a diff matches on |
| `obligation_key` | `<rulebook_id>:<key>` |
| `source` | `document`, `section`, `heading`, `page`, `version`, `sha256` of the file |
| `text` | The obligation, verbatim |
| `type` | `requirement` (must, shall), `prohibition` (must not, may not), `recommendation` (should), `permission` (may) |
| `applies_to` | From an `Applies to:` line under the heading, else the sentence's subject (`licensed firm`) |
| `effective_date` | The date the paragraph states, else the rulebook's `Effective:` date. `effective_explicit` says which |
| `status` | `in_force`, `withdrawn` (marked `[Withdrawn]`, `[Repealed]`), `draft` (rulebook `Status: draft`) |
| `data_classes` | Tags from words in the text: `personal_data`, `transaction_data`, `payment_data`, `customer_identity`, `authentication`, `incident_data`, `records`, `security_logs` |

## In the KG

The ontology pack `banking-regulatory` grants two kinds (`ensure_pack` assigns the pack):

- `rulebook_version`: one per ingested (rulebook, version), with the file hash, format, counts.
  It `contains` each of its obligations.
- `obligation`: one per obligation per version, the text as the node body.

A new version writes new nodes. Earlier versions are never rewritten, so any two versions can be
compared. Person-ingested nodes are `governed`; a model-assisted ingest writes `inferred`.
Ingesting the same file twice changes nothing; a different file for an existing version is refused
unless `replace` is set. Every ingest writes a `kg_audit` row (`obligations.ingest`).

## What the parser reads

Header lines (`Version:`, `Effective:`, `Status:`, `Issued by:`; or HTML `<meta name="rulebook-version">`,
`rulebook-effective`, `rulebook-regulator`), numbered headings (`2. Incident reporting`), numbered
paragraphs (`2.1 A firm must ...`) and an optional `Applies to: a, b` line. A paragraph with no
obligation verb is skipped and listed in `skipped`. No version found or no obligation found is
refused in words. Explicit arguments (`version`, `title`, `regulator`, `effective_date`) override the header.

## Diff

`diff_versions` compares two versions by `key`: `added`, `removed`, and `changed` (each with the
`fields` that differ among `text`, `type`, `applies_to`, `effective_date`, `status`,
`data_classes`, plus `before` and `after`). A rulebook-wide date change alone is not a change; a
paragraph that only moved to a new number with identical text is `changed` with `fields: ["key"]`.

## API (`/v1/regulatory/obligations`)

| Call | Permission |
|---|---|
| `GET /` list: `project_id`, `actor`, `rulebook_id`, `version`, `status`, `type`, `data_class`, `q`, `limit`, `offset`. Latest version of each rulebook unless `version` is given | `knowledge:read` |
| `GET /{id}` one obligation | `knowledge:read` |
| `GET /rulebooks` ingested versions | `knowledge:read` |
| `GET /diff?rulebook_id&from_version&to_version` | `knowledge:read` |
| `POST /ingest` body: `project_id`, `actor`, `step_up: "confirmed"`, `filename`, `content_base64`, optional `version`, `rulebook_id`, `title`, `regulator`, `effective_date`, `replace`, `model_assist` | `knowledge:manage` |

The ingest result carries `previous_version` and `diff` against it.

## Interface for other streams

```python
from boss_engine.services import regulatory
from boss_engine.services.regulatory import synthetic

regulatory.ensure_pack(conn, project_id=p)
regulatory.ingest_rulebook(conn, project_id=p, payload=bytes_, filename="rb.pdf",
                           actor_ref="person-or-agent-id")          # -> {rulebook_id, version, diff, ...}
regulatory.list_obligations(conn, project_id=p, rulebook_id=None, version=None)   # {"obligations", "total"}
regulatory.get_obligation(conn, project_id=p, obligation_id=id_)
regulatory.diff_versions(conn, project_id=p, rulebook_id=r, from_version="1.0", to_version="2.0")
regulatory.diff_obligation_sets(before, after)                       # pure, no database
synthetic.ingest_synthetic(conn, project_id=p)                       # both synthetic versions
synthetic.rulebook_bytes("2.0", "pdf")                               # or "html", "text"
```

The synthetic rulebook (a fictional regulator, v1.0 and v2.0) differs in exactly three ways:
`3.4` added, `2.1` changed (72 to 24 hours), `3.2` removed (`synthetic.EXPECTED_DIFF`).

## Model-assisted path (optional, off by default)

`refine.make_refiner(ask)` re-classifies `type`, `applies_to` and `data_classes` for obligations the
rules read poorly. It can never change the text, key or status, and values outside the allowed sets
are ignored. `refine.engine_ask(...)` builds `ask` on the existing governed role-agent path
(`engine_contract.run_verdict`), so spend is reserved and attributed as for rulebook extraction. An
ingest that used a refiner is written as `inferred` (a proposal), never `governed`. The API opts in
with `model_assist: true`.

## Limits

Scanned PDFs without a text layer are refused. Obligations that span a table or have no paragraph
number get section-based keys, which can shift between versions and then show as added plus removed.
