# Portable workflows: `boss-workflow.v1.json`

One workflow travels between BOSS installs as a single JSON document. Project portability
(`services/portability.py`, `docs` on BOSSAPP-837) moves a whole configured project; this format
is the smaller unit a team hands around — one working workflow — and the unit Solution Packs
bundle. There is no second workflow engine: export reads what the runtime stores, and import
replays through the same services every console save uses.

Engine module: `engine/boss_engine/services/workflow_io.py` (standalone, small public surface).
HTTP surface: `apps/api/app/routers/workflow_io.py`. Agent/MCP tools:
`engine/boss_engine/tools/workflow_io_tools.py` (`export_workflow_document`,
`preview_workflow_import`, `import_workflow_document` — listed by the BOSS MCP server like every
registry tool).

## The format

```json
{
  "format": "boss-workflow.v1",
  "schema_version": 1,
  "workflow": {
    "workflow_key": "docs_review",
    "name": "Docs review",
    "description": "search then gate",
    "spec": { "entry_step": "...", "steps": [ ... ] }
  },
  "requires": {
    "roles":       ["builder"],
    "skills":      [{"skill_key": "house_style", "label": "House style", "behaviour_kind": "guide"}],
    "mcp_servers": [{"name": "docs", "transport": "http", "tools": ["search"]}],
    "secrets":     [{"vault_ref": "BOSS_..._MCP_DOCS_TOKEN_...", "kind": "api_token",
                     "server": "docs", "value": null, "placeholder": true}]
  },
  "custom_steps": [{"step_key": "search_docs", "label": "Search docs", "binding_kind": "mcp_tool",
                    "skill_key": null, "server": "docs", "mcp_tool_name": "search",
                    "inputs": [], "produces": [], "knowledge": "", "summary": ""}],
  "gates": [{"step_id": "gather", "kind": "manual_approval", "question": "Run the docs search?"},
            {"step_id": "gate",   "kind": "decision",        "question": "Ship it?"}],
  "source": {"install_id": "...", "exported_at": "...", "exported_by": "..."},
  "checksum": "sha256:..."
}
```

* **The spec travels as the runtime stores it**, minus install-local stamps (`step_agent_rules`,
  `quality_bar_set_by`), which every publish rewrites — so two installs' exports of the same
  workflow stay comparable.
* **Roles are referenced by role key** (`captain: "builder"`), exactly as steps name them —
  never a user id, account or person. `requires.roles` lists every role key the spec names
  (`human` is a gate's answerer, not a role, and is left out).
* **Secrets never travel.** A required MCP server's token appears only as its **vault ref
  name** (`secret_refs.ref_key`) with `value: null`. Nothing that could read a value (the
  secret store, `secret_material`, a server's stored auth) is ever called, and every export
  passes through the same class-wide secret-shape guard project portability enforces
  (`assert_no_secret_values`): a document still carrying a value under any secret-shaped key is
  refused before it leaves.
* **`custom_steps`** carries the project-defined steps the spec binds, with their server named
  by MCP server **name** and their skill by **skill key** (install-local ids never travel), so
  import can recreate them.
* **`gates`** is a readable summary of where a person decides (decision steps and manual
  approvals); the authoritative shape stays in the spec.

## Integrity

`checksum` is `sha256:` over the document's **canonical JSON** (keys sorted, `,`/`:` separators)
with the checksum field itself left out. `validate_document` recomputes it on every preview and
import: a document whose content was edited, cut or corrupted is refused
(`WorkflowIOTampered`, HTTP 422) — export it again rather than repairing it by hand. A
`schema_version` newer than the install reads is refused with what is supported.

## The boundary: what a v1 document's strings may be

An imported document is remote input, and an import hands its content to the same machinery a
console save uses (the publisher, the custom-step service, events). So `validate_document`
severs that flow as a class, before anything downstream runs:

- **Identifiers** (`workflow_key`, step ids, role keys, custom step keys, skill keys, MCP
  server and tool names, vault ref names — and the caller's `project_id` and `actor`) must
  match the runtime's own tight key rules (letters, digits, `_` `.` `-`, with the same shapes
  `workflows` and `workflow_custom_steps` enforce). A path shape (`../`), a URL shape
  (`https://…`), a newline or a control character in any of them refuses the whole document.
- **Text** (names, descriptions, questions, knowledge) is printable ASCII plus newline and
  tab; `\r\n` is normalised to `\n`; any other control character refuses the document.
- Every string that passes is **rebuilt character by character from constant tables** — the
  identity function for a valid document — so downstream code never handles the request's own
  bytes. Size is bounded too (field lengths, node count, nesting depth).

The refusal is a plain `WorkflowIOError` (HTTP 422) naming the field, never echoing the
hostile value, and it lands at preview and at import alike, before anything is written.

## Preview semantics

`POST /v1/projects/{project_id}/workflows/import/preview` (or `preview_import`,
`preview_workflow_import`) answers **before anything is written**:

* `unknown_roles` — role keys the spec names that the target project's roster does not have;
* `missing_skills` — required skill keys the target has no definition for;
* `missing_mcp_servers` — required server names not registered on the target;
* `missing_mcp_grants` — servers that exist but that **no agent is granted** (an MCP server's
  reach is granted to an agent, never to a step);
* `secrets_to_provide` — vault ref names with no active `secret_refs` row on the target;
* `custom_steps` — per carried step: `exists`, `create`, or `blocked` (with what blocks it);
* `action` — `create` / `update` / `unchanged` / `refused` for the workflow itself;
* `would_publish` — the real answer: the import is **dry-run inside a savepoint and rolled
  back**, so the verdict is `workflows.publish_version`'s own, not a re-implementation.

The static lists are advisory detail; `would_publish.ok` is the gate the import enforces.

## Import and idempotency

`POST /v1/projects/{project_id}/workflows/import` (or `import_workflow`,
`import_workflow_document`) replays the document through the governed services: missing carried
custom steps are created (`workflow_custom_steps.create`), the definition is created in the
**product namespace** if absent (`workflows.create_definition`), and the spec is published
(`workflows.publish_version`) — with every check a console save gets.

* **Idempotent.** The workflow's stable identity is its `workflow_key`; identical content is
  deduplicated by the version store's `content_hash`. Importing the same document twice yields
  **one workflow, unchanged**: same definition, same version, no second row.
* **Blocked means nothing written.** When the target is missing what the workflow needs (an
  unknown role key, a missing skill or server a custom step binds), the replay is rolled back
  to its savepoint and the refusal carries the full preview (`WorkflowIOBlocked`, HTTP 409).
  Set the gaps up — Agent Studio for roles and grants, Skills & MCP for servers and skills,
  the environment's secrets for each named vault ref — then import again.
* A `workflow_key` held by one of **BOSS's own (system) workflows** on the target is refused;
  BOSS's own workflows are also never exported (every install ships them).
* An existing definition keeps the name its operator gave it; the document's name is used only
  when the definition is created.

## For the pack-format stream

`workflow_io` is deliberately standalone: `export_workflow(connection, *, project_id,
workflow_key, actor) -> dict` returns the finished document (checksummed, secret-guarded);
`validate_document`, `preview_import` and `import_workflow` take the document as a plain dict.
A pack bundles documents as opaque members — their own checksums keep per-member integrity —
and installs them by calling `preview_import` / `import_workflow` per member.

Pinned in `engine/tests/test_a_workflow_travels_as_a_portable_document.py` and
`apps/api/tests/test_workflow_io_api.py`.
