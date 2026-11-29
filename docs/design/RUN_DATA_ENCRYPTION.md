# Run data encryption at rest, with a customer-managed key

Ticket: BOSSAPP-1522. Status:

- **Part 1 is merged** (#393): this design, plus key management.
- **Part 2** is built in steps:
  - **PR A:** the in-SQL guard test, `run_content:read` with its audit, and the first sealed
    column, a build's files.
  - **PR B:** the remaining columns, with their migrations.
  - **PR C:** the installer, the backup and the recovery flag.

The security reviews' findings are folded in (§16), the reviewer's answers to the open questions
are adopted (§14), and the operator's decision of 2026-11-29 keeps transcripts and briefs
plaintext (§2, §5.3).

**Switches**

- `BOSS_RUN_DATA_ENCRYPTION=on` seals the columns that are wired, and runs the background
  migration. With it off, nothing changes. A row sealed earlier stays readable after it is
  turned off.
- `BOSS_RUN_DATA_ENCRYPT_TRANSCRIPTS` is off and has only an off path (§5.3).

## 1. The problem

BOSS already envelope-encrypts the secrets it owns: authenticator secrets, connected accounts and
app secrets live in `identity_vault_items` (`engine/boss_engine/identity/vault.py`): AES-256-GCM,
a data key per row, AAD bound to the row. Run data does not get the same protection. It is
redacted, but it is stored as plaintext JSONB or TEXT. It holds the customer's code, prompts and
model answers:

| What | Where | What it holds |
| --- | --- | --- |
| Step outputs and inputs | `workflow_step_runs.output`, `.input` | agent results, diffs, review text, deploy facts |
| Run inputs and outputs | `workflow_runs.input`, `.output`, `.context` | the brief, the directive, the ticket, each step's merged output |
| Agent transcripts | `agent_turns.content` | every prompt, completion, tool call and tool result |
| Saved build files | `code_task_runs.finalize_ctx` → `saved_workspace`, `pending_diff`, `inherited_design` | every file a build wrote, the diff, the design (about 300 KB a run) |
| Trace payloads | `trace_payloads.body` | span inputs and outputs |
| Conversations | `agent_conversation_turns.content`, `.payload`; `agent_chat_turns.result` | room messages and proposals |

The vault's master key is a file on the identity volume (`/var/lib/boss/identity/master.key`;
`docs/community/IDENTITY_UPGRADE.md`, "Back up the encryption key"). No external KMS can hold it,
and the only rotation is `boss identity rotate-master-key`, which does all its work in one
transaction. So a database dump, a stolen backup or a read-only SQL credential exposes every
customer's code and transcripts. An enterprise buyer will ask three things:

- whose key protects the data;
- can that key be revoked;
- can it be rotated.

Today the answer to all three is "a file next to the database".

## 2. Goals and non-goals

**Goals**

- The high-value run data is ciphertext in Postgres, in its WAL, in `pg_dump` output and in
  backups.
- The master key can live in the customer's KMS: HashiCorp Vault Transit, AWS KMS, GCP Cloud
  KMS or Azure Key Vault. The file keyring stays the default, so a laptop install needs nothing.
- Rotation runs with no downtime and is resumable. There is a runbook for it.
- Reading decrypted content needs its own permission, separate from seeing a run's metadata.
  Every decrypting read is audited.
- Existing plaintext rows are encrypted in the background, resumably.
- Failure modes are explicit. Nothing ever falls back to plaintext.
- Memory and latency are bounded. This matters on 16 GB laptops, after the `finalize_ctx`
  memory leak (BOSSAPP-1506).

**Non-goals**

- **Searchable encryption.** Postgres never searches ciphertext (§5).
- **Encrypting transcripts and briefs in this version.** The operator decided on 2026-11-29 that
  encryption must not break agents' and people's search of the logs across all runs. These stay
  plaintext:
  - `agent_turns.content`, the transcripts;
  - the run brief and directive: `workflow_runs.input->>'title'` and `->>'directive'`.

  They are protected by disk encryption and the database's access controls, and every search
  keeps working exactly as today. The setting `BOSS_RUN_DATA_ENCRYPT_TRANSCRIPTS` (default
  off) is the switch for the future. Turning it on would encrypt transcripts and briefs, and it
  disables search inside them across runs. Only the off path exists now; the on path is a
  documented follow-up (§5.3).
- **Encrypting metadata.** Status, timings, ids, costs, titles and the small "control" keys that
  the scheduler joins on stay plaintext (§4).
- **Protecting against a compromised running API.** The process that serves the console must be
  able to decrypt. Encryption at rest protects the stored bytes, not the live process.
- **Replacing redaction.** Redaction still runs first. Secrets are never stored, encrypted or not.
- **Encrypting the vault's own items.** The vault keeps its own key. Moving the vault's KEK behind
  the same providers is a follow-up (§14, question 6).

## 3. The envelope scheme

```
master key (provider)  ── wraps ──>  data key (one per scope)  ── seals ──>  each value
  file keyring / Transit /              run_data_keys.wrapped                0x01 ‖ nonce ‖ AES-256-GCM
  AWS KMS / GCP KMS / Azure KV          + binding tag
```

**Scope.** One data key per run, not per row. The scopes are:

- `workflow_run`: the root workflow run. Its steps and child runs use the root's key, so a
  run's data is one unit to shred.
- `code_task_run`
- `agent_run`: transcripts and traces of runs outside a workflow.
- `conversation`

One key per run means one KMS call per run, not one per value. Deleting the key makes the run's
data unreadable in the live database at once. A backup taken earlier still holds a copy of the
key row, so its copy of the data becomes unreadable only once that backup has aged out (§10).

**Data key wrap.** The provider wraps the data key with
`key_aad = "rdk" ‖ scope_kind ‖ scope_id ‖ project_id`. The parts are joined by `0x1F`, a byte
that is refused inside any part. How the AAD reaches each provider:

- **Vault Transit:** as `associated_data`.
- **AWS KMS:** as the encryption context `{"boss-aad-sha256": hex}`, a digest. Cloud audit logs
  record the context in the clear, and run ids are not the provider's to log.
- **GCP Cloud KMS:** as `additionalAuthenticatedData`, also the digest.
- **Azure Key Vault:** `wrapkey` takes no AAD.

**Binding tag.** For every provider, BOSS also stores
`binding = HMAC-SHA256(data key, label ‖ key_aad)[:16]` and checks it after every unwrap. A
wrapped key copied to another run, or to another project, is refused even on Azure.

**Value seal.** Each value is sealed as `0x01 ‖ nonce(12) ‖ AES-256-GCM(data key, value, aad)`,
where `aad = table ‖ column ‖ row_id ‖ project_id`. A ciphertext moved to another row, another
column or another project fails to open. A fresh 96-bit nonce is drawn for each seal. Even a
long run that seals 2^32 values keeps the nonce-collision risk far below 2^-32, well within
GCM's limits.

**Where the code lives.**

- `engine/boss_engine/identity/key_providers.py` holds the provider interface and its five
  implementations.
- `engine/boss_engine/identity/run_data_keys.py` holds the data keys, the binding, seal and
  open, and rotation.
- It is the only module that unwraps, enforced by
  `engine/tests/test_run_data_keys.py::test_only_run_data_keys_unwraps_a_run_data_key`. This is
  the same rule as the vault's R9.

**Tables** (`db/schema.sql`, at the end):

- `run_data_master_keys(master_key_id, provider, key_ref, status active|retiring|retired)`. One
  row per key version. At most one row is `active`, enforced by a unique partial index. The
  table names keys and never holds material.
- `run_data_keys(id, project_id, scope_kind, scope_id, master_key_id, wrapped, binding,
  rewrap_error)`. Its key is `UNIQUE (scope_kind, scope_id)`. The table has a `project_id`, so
  `services/projects_delete.py` removes these rows with the project.

**Ciphertext columns (Part 2).**

- Each encrypted column gets a sibling `BYTEA` (`output_enc`, `content_enc` and so on) and keeps
  its plaintext column for metadata or a placeholder.
- A row is in one of three states:
  - plaintext and not yet migrated;
  - sealed, where the `_enc` column is set and the plaintext column is reduced to its metadata;
  - shredded, where the key is gone.
- Readers go through one function per table (§4), never `SELECT output`.

## 4. Which columns, and what stays plaintext

Part 2 encrypts in this order: highest value first, smallest blast radius first.

| # | Column | What gets encrypted | What stays plaintext, and why |
| --- | --- | --- | --- |
| 1 | `code_task_runs.finalize_ctx` | The three file keys `saved_workspace`, `pending_diff` and `inherited_design` move to `finalize_files_enc BYTEA` | `finalize_ctx` keeps every other key, all ~110 facts that SQL reads (`root_run_id`, `workflow_run_id`, `app_id`, `merge`, …). It also keeps the trigger key `no_pull_request` and the 93 in-SQL `finalize_ctx \|\|` merges. A new `finalize_files_meta JSONB` holds what list views show: `pending_diff [{path, bytes}]`, `saved_workspace {file_count, files[{path}]}`, `inherited_design {plan_ok, source, prd_decision_id}` |
| 2 | `agent_turns.content` | **Not in this version** (operator decision 2026-11-29, §2): it stays plaintext so search across runs keeps working. `BOSS_RUN_DATA_ENCRYPT_TRANSCRIPTS` is the follow-up switch | everything, as today |
| 3 | `workflow_step_runs.output`, `.input` | The bulk of the output moves to `output_enc`. `input` moves to `input_enc` | A new `output_meta JSONB` holds the control keys the scheduler joins on (list in §5.1) |
| 4 | `workflow_runs.input`, `.output`, `.context` | `input_enc` (all of the input except the brief), `output_enc`, `context_enc` | The brief stays plaintext, so search across runs keeps working (§2): `title` and `directive` live in `input_meta`, as do the routing keys `incident_id`, `app_key`, `exception_group_id`, `adopt_*` and whether a `ticket` is present |
| 5 | `trace_payloads.body` | `body_enc`. Cold storage receives the ciphertext as it is | `bytes`, `sha256`, which becomes an HMAC (§14, question 4), `redactions`, `clipped` |
| 6 | `agent_conversation_turns.content`, `.payload`; `agent_chat_turns.result` | **Not in this version**: they are agent logs and stay plaintext so search across runs keeps working (operator 2026-11-29, §5.7) | everything, as today |

**Why `finalize_ctx` uses a sibling column.** The three file keys are about 94% of the column's
bytes. Taking them out of `finalize_ctx` keeps every other in-SQL reader and merge working
unchanged. It also finishes what BOSSAPP-1506 started: list reads no longer even skip over the
files.

**`inherited_design.plan` is encrypted.** The plan is real content. Build lists show `plan_ok` and
`source`; the build page decrypts the plan for one run (§14, question 1, decided).

### 4.1 What plaintext metadata may hold

The plaintext columns that stay, and the new `*_meta` columns, must not become a second copy of
the content. The rules:

- **Ids, enums, booleans, counts and timestamps** stay as they are. These are the keys the
  scheduler joins on.
- **Free text is capped and redacted.** These fields are cut to 200 characters and passed
  through the redactor before they are written:
  - `output_meta.note` and `output_meta.skip_reason`;
  - `agent_turns.error`;
  - `workflow_runs.title`.
- **Anything that can carry content is sealed, not kept.** `output_meta.deploy_fixes` keeps
  only a count; the fixes themselves stay in the sealed output.
- **Paths are capped.** `finalize_files_meta` keeps paths and sizes, which list views need.
  It keeps at most 500 paths, each cut to 300 characters. The rest are counted
  (`more_files: N`) and readable only in the sealed column.
- **Enforced by one function per table.** `step_output_meta(output)` and its siblings are the
  only writers of a meta column. Each has an allowlist of keys with a type and a cap, and a
  test holds each column to its allowlist.

**Accepted leakage.** Sizes and lengths are not hidden. `content_bytes`, `bytes`, the file sizes
in `finalize_files_meta` and the ciphertext length all show roughly how much a run wrote. They
do not show what it wrote. Padding to size buckets is not done in v1.

## 5. Queries that filter or search on these columns

Postgres never sees plaintext again, so every statement that reads inside these columns in SQL
has to change. An inventory of `engine/` and `apps/api/` (tests excluded) and `db/schema.sql`
found the following. Each class has one plan.

**The enforcing test comes first.** Before the first column moves, Part 2 adds a test that
scans every SQL string in `engine/` and `apps/api/` for in-SQL reads of a column being
encrypted: `output->`, `output ?`, `output ||`, `input->`, `context ||`, `content` inside
`to_tsvector`/`left()`/`strpos`, `body::text`, `payload->`. It starts with today's list of
known sites as an allowlist, and each column's PR empties its part of the list. A new in-SQL
read of an encrypted column then fails CI instead of silently matching ciphertext.

### 5.1 `workflow_step_runs.output` and `.input`

There are about 75 in-SQL uses. All of them read a small, fixed set of control keys:

- **ids:** `code_task_run_id`, `launched_code_task_run_id`, `run_id`, `build_run_id`,
  `meeting_run_id`, `discovery_id`, `base_run_id`, and the sha keys bound as `:k`.
- **the await handle:** `await {kind, id, decision_id}`.
- **flags:** `waiting_on_person`, `recovery_resume_on_update`, `tolerated_by_join`,
  `error_path_taken`, `for_each_failed`, `status`, `note`, `self_fix.id`, `ran_as`,
  `skip_reason`, `skipped_by`.
- **deploy facts:** `pull_request_url`, `capability`, `deploy_failure.{target_id, commit}`,
  `stack_target_id`, `stack_deployment_id`, `deploy_fixes`.

**Plan.** Add a plaintext `output_meta JSONB`. It holds exactly these keys, picked by one
function, `step_output_meta(output)`, with the keys listed in code and checked by a test. That
function runs at every write. The SQL readers and in-SQL merges move from `output` to
`output_meta` in one mechanical pass. The bulk of the output is sealed.

The readers that move:

- `identity/maintenance.py:57`, the live-run fragment
- `tools/builtin.py:6142`
- `turn_subject.py:857`
- `debug_session.py:595`
- `quality_bar.py:243`
- `start_project.py:363`
- `decisions.py:238, 2291`
- `cleared_causes.py:379`
- `approved_prd_design.py:92`
- `deploy_repair.py:482`
- `deploy_truth.py:336–352`
- `workflow_precheck.py:2757`
- `workflow_precheck_behaviour.py:279`
- `workflow_capability_runner.py:453, 1960, 2179–2193, 2367, 2577, 9050, 9105`
- `workflows.py:5683, 5742, 5821`
- `workflow_costs.py:103`, the lateral join over six id paths
- `project_experience/add_project.py:884`
- `project_experience/cards.py:70`
- `agent_acts.py:1196`

Three cases that need more than the move:

- **A substring scan.** `project_experience/knowledge.py:667` runs `m.output::text LIKE
  '%meeting_id%'` over the whole output. It becomes an equality on
  `output_meta->>'meeting_run_id'` or `->'await'->>'id'`.
- **Merges that carry the bulk result.** These are the step-completion paths:
  - `workflows.py:5027, 6050, 6408, 6726, 7303, 7450, 7616, 6823`
  - `workflow_capability_runner.py:5249, 5374, 5651, 5678, 5943, 7102, 7183, 7404, 7666, 7714`

  Today they run `output = output || :o`. They become a Python read-modify-write: open the
  output, merge, re-seal, and recompute `output_meta`. The step's lease or `FOR UPDATE` lock is
  held for this; every one of these paths already holds one.
- **Merges of control keys only.** Examples are `- 'waiting_on_person'`,
  `- 'recovery_resume_on_update'`, `|| jsonb_build_object('await', …)`, `agent_acts.py:967`
  `ran_as`, and `self_fix.py:1001` with its `WHERE output->'self_fix'->>'id'`. These move to
  `output_meta`.

One write also moves to Python. `input` is merged in SQL only for the `for_each` fan-out
(`workflows.py:4966`). That merge moves into the step INSERT (`workflows.py:3791`), which is the
only writer.

### 5.2 `workflow_runs.input`, `.output` and `.context`

**`input`**

- About 10 readers select `->>'title'` or `->>'directive'`. The title becomes a plaintext
  `title` column, filled at the INSERT (`workflows.py:3642`, `failure_replay.py:98`).
- `work_search.py:76`, the run search, runs ILIKE over the title and the directive. **It is
  unchanged.** The brief stays plaintext (operator decision 2026-11-29, §2): the search reads
  `input_meta->>'title'` and `->>'directive'` instead of `input->>…`, with the same ILIKE across
  all runs. Only the rest of the input is sealed.
- These keys go to `input_meta`:
  - `incident_response.py:288`
  - `security_review_steps.py:316`
  - `knowledge/dq_platform.py:491`
  - `dq_incident_pipeline.py:1854`
  - `run_decisions.py:461`, the `adopt_*` join
  - `ticket_sync.py:856`, `? 'ticket'`
- The in-SQL merges become a Python read-modify-write under the run row's lock:
  - `ticket_sync.py:1481`, `jsonb_set(input,'{ticket}',…)`
  - `apps/api/app/main.py:28218`, `apps/api/app/main.py:28276`, `input || :v`
- The one-off migration at `schema.sql:11105` (`kg_nodes` from `r.input->>'title'`) runs before
  the cutover. It is idempotent, so it is marked done.

**`context`**

The four `context = context || :output` merges are the hottest path: each step's output merges
into the run.

- `workflows.py:4695, 6366, 7105`
- `workflow_test_runs.py:391`

They become a Python read-modify-write under the run row lock, which the step-completion path
already takes. `workflows.py:6000` runs `SET output = context`. It becomes a Python copy that
re-seals with `column = output`, because the AAD names the column.

### 5.3 `agent_turns.content`: stays plaintext in this version

**Operator decision, 2026-11-29:** "I don't want the encryption to break the search of the logs
by agents across all runs." So transcripts are not encrypted in this version:

- The GIN full-text index (`schema.sql:4258`) and the activity search
  (`activity_sql.py:341, 345`) stay exactly as they are.
- No reader of `agent_turns` changes. That includes the procedural-priors job
  (`knowledge/procedural_priors.py`, `build_priors`), which reads every run's turns in the org.
- Transcripts are protected by disk encryption and the database's access controls, like any
  other plaintext column.

**The follow-up switch, `BOSS_RUN_DATA_ENCRYPT_TRANSCRIPTS`.** It is default off, and only the
off path is implemented now. Turning it on would encrypt transcripts and briefs, and it
**disables search inside them across runs**. The plan for it:

- seal `content` per run;
- drop the index;
- open rows in Python for one run at a time, with the per-reader plan in the table below;
- run `build_priors` in bounded batches as an audited system read.

Cross-run keyword search could later come back through a blind index, an HMAC of normalised
tokens under an install key. That index leaks token frequencies, which is why it is not the
default.

**Every reader of `agent_turns`**, and its plan **for when the switch is on**. With the switch
off, none of them changes. `git grep -l "FROM agent_turns\|JOIN agent_turns"` over
`engine/` and `apps/`, tests excluded, finds 16 files. Each is listed with what it reads and its
plan. "Metadata only" means the reader never touches `content` and needs no change.

| File | What it reads | Plan |
| --- | --- | --- |
| `harness_bench/metrics.py` | row and tool-call counts | Metadata only |
| `services/run_liveness.py`, `shepherd_service.py`, `system_doctor.py`, `stuck_work.py` | `max(created_at)`, counts | Metadata only |
| `services/scorecards.py` | `role_key`, tool-call count | Metadata only |
| `services/agent_acts.py:2158` | the last 3 completions of one act | Opened in Python, one act; a person's view needs `run_content:read` |
| `services/agent_acts.py` (tool-call count, tool list) | `direction`, `tool_name`, `ok`, `latency_ms` | Metadata only |
| `services/build_detail.py:282, 471` | one run's tool calls and results, `content` included | Opened in Python for one run (the rows are already capped at 2,000); the build page shows content only with `run_content:read` |
| `services/build_profile.py` | one run's turns (`_TURN_COLS`) | Opened in Python for one run |
| `services/factory_view.py:2111` | the last completion per act (`DISTINCT ON`), for a list of acts | Opened in Python. The list is bounded by the acts on screen. Lists without `run_content:read` show the metadata line only |
| `services/factory_view.py:2351` | the latest tool call of one open act | Opened in Python, one row |
| `services/input_fidelity.py:754` | one run's tool calls and results | Opened in Python for one run. A system read by the fidelity gate, audited as such |
| `services/knowledge/context_graph.py:516` | one run's tool calls (`project_agent_tool_calls`) | Opened in Python for one run |
| `services/knowledge/pipeline_trace.py:246` | one run's tool calls | Opened in Python for one run |
| `services/knowledge/procedural_priors.py:351–377` (`build_priors`, run by `memory_api.build_priors_job`) | **every run's turns in the org, across runs**, parsed in Python | Stays working: the SQL keeps selecting by org and high-water mark (`created_at`, which stays plaintext), in bounded batches. Each row is opened in Python with its run's data key (cached per run), then parsed exactly as today. It is a SYSTEM read: no `run_content:read`, one coalesced `run_data.decrypted` event per job run (actor the system job, the number of runs opened). The high-water mark is unchanged |
| `services/improve_boss.py:1240` | `LEFT(content, 600)` | The sealed value is selected and cut in Python |
| `tools/builtin.py:7976, 7986, 8287, 8292` | `left(content, 300 / 400)` in agent tools | The same. The agent's run token reads its own run; another run's turns need the reader to hold `run_content:read` |
| `services/activity_sql.py` / `activity_log.py` (alias `t`, so not matched by the grep) | the full-text index and `strpos` search over content | With the switch on, search inside content becomes run-scoped only. That is why the switch is off |

### 5.4 `code_task_runs.finalize_ctx`

The only SQL that reads inside the three file keys is `run_payload.lean_finalize_ctx`, plus one
merge at `governed_code_task_service.py:7139`, `|| jsonb_build_object('saved_workspace', …)`.

- `lean_finalize_ctx` becomes `finalize_ctx || finalize_files_meta`. That is cheaper than today's
  `jsonb_array_elements` over the bodies.
- The 18 multi-row readers that use it are unchanged.
- The merge writes `finalize_files_enc` and the meta instead.
- The Python writers become `put_build_files(run_id, files)`:
  - `governed_code_task_service.py:12900`, with its write at `:12919`
  - `code_task_service.py:1505, 2704`
- The single-run readers call `build_files(run_id)`:
  - resume and repair: `governed_code_task_service.py:1026`
  - the verifier ratchet
  - `build_detail.py:103`
  - `apps/api/app/main.py:12744`
  - `app_root`
  - `benchmark_apps`
  - `apply`

**Review of #404 (PR A), what changed in the build-files layout:**

- **One copy of the files at a time.** Once a row is sealed, its sealed column is the current
  copy, whatever the switch says. A write with encryption turned off opens the files and writes
  them back as plaintext, and clears the sealed copy in the same UPDATE. So a stale sealed diff
  can never win over a newer plaintext one.
- **Unavailable, never empty.** A read of sealed files that cannot be opened returns
  `{_content_unavailable: code}`, and every caller handles it:
  - a resume that would seed from them fails the attempt as `infra` /
    `build_files_unavailable`, saying why, instead of rebuilding from nothing;
  - a gate override or waiver answers "cannot be opened right now";
  - an inherited plan is planned afresh, with an event saying so;
  - "kept work" stays true.
- **A blocked build is never lost.** The gate-block diff is written in its own savepoint. A key
  provider that does not answer cannot roll back the block, its failing gates or the budget
  release: the build is blocked either way, and records `pending_diff_unsaved`.
- **Migration, row by row.** Each row is sealed in its own savepoint, and the seal is opened
  back before the plaintext is removed.
  - A row that cannot be sealed is marked `finalize_files_error`, logged as a warning, shown by
    the system doctor (`run_data_unsealed`), and retried with `run-data-keys rewrap
    --retry-errors`.
  - An unreachable provider pauses the batch with nothing marked.
- **Still plaintext, sealed in a later PR:** the plan also lives in `code_task_runs.state.design`
  and in `finalize_ctx.parent_design` (up to 12 KB, `code_task_service.py:1516`).
- **Path cap:** `app_root.identity_paths` reads paths from the list summary. Once sealed, that
  summary caps a build at 500 paths (§4.1), so a build with more files is matched by its first
  500.
- **Fail closed:** a decrypting read whose audit cannot be written (no org) is refused.

### 5.5 Trace payloads and conversations

- **Trace payloads.** The hot→cold sweep `trace_payloads.py:287` selects `body::text` and
  uploads it. It uploads `body_enc` as it is, so cold storage holds ciphertext too, under the
  same key.
- **Conversations and chat turns** stay plaintext (§5.7). The in-SQL reads of `payload`
  (`agent_converse.py:1671, 1685`, `conversation_spend.py:102`) are unchanged.

### 5.6 What is not affected

- No view reads these columns: `run_ledger`, `inbox_items`, `agent_decisions` and the others
  were checked.
- The only trigger involved is `code_task_runs_no_silent_completion`. It reads
  `finalize_ctx->'no_pull_request'`, which stays plaintext.

### 5.7 What stays plaintext so search keeps working

The operator's rule (2026-11-29): before a column is sealed, check whether any search, filter,
activity or log view, agent tool, MCP tool or export searches or lists its content across runs.
If one does, the column stays plaintext. It is protected by disk encryption and the database's
access controls, and it is listed here with the reason.

| Column | Why it stays plaintext | Switch for later |
| --- | --- | --- |
| `agent_turns.content` (transcripts) | The activity log's full-text index and search (`activity_sql.py:341, 345`), agents' log search, and `procedural_priors.build_priors` reading every run's turns | `BOSS_RUN_DATA_ENCRYPT_TRANSCRIPTS` (off; on is a follow-up, with a blind-index option) |
| The run brief: `workflow_runs.input->>'title'`, `->>'directive'` | The run search (`work_search.py:76`) runs ILIKE across all runs | The same switch |
| `agent_conversation_turns.content`, `.payload` | Agent logs: conversation history that agents and people search and recall across runs | The same switch |
| `agent_chat_turns.result` | Agent logs: chat turns, kept with conversations | The same switch |
| Step outputs and inputs, the rest of the run input, run output and context | **Inventory pending**, reported before the hot path changes (§5.1, §5.2) | Decided per column from that inventory |

## 6. Performance and memory

**Cost per read and write**

- **KMS calls.** There is one wrap per new run, and one unwrap per run per API process every
  `CACHE_TTL_S` (300 s) while the run is read. It is never once per value. A Transit or KMS call
  is 2–20 ms on a LAN and 20–80 ms across regions. The file keyring takes microseconds.
- **AES-GCM.** About 1–2 GB/s on one core with AES-NI. A 300 KB saved workspace seals or opens
  in about 0.2 ms. A transcript page of 200 turns at 4 KB each takes about 0.5 ms.
- **Storage.** Each value grows by 29 bytes. `BYTEA` is TOAST-compressed by Postgres, but
  ciphertext does not compress, so the file columns grow by their current compression ratio:
  JSONB TOAST is about 2–3× on code. Part 2 compresses `finalize_files_enc` only with zlib
  before sealing, level 1, inside the seal format version. That keeps the build files at or
  under today's size. Trace payloads are not compressed (§14, question 3).

**Memory, bounded by construction**

- The data key cache is an LRU of at most `CACHE_MAX` = 512 entries, about 100 KB. Entries expire
  after `CACHE_TTL_S`. It is the only long-lived state, and
  `test_the_data_key_cache_is_bounded_and_expires` holds it to the bound.
- Multi-row reads never open sealed columns. A list returns metadata only: `lean_finalize_ctx`
  and `output_meta`. This is BOSSAPP-1506's rule, now structural. A list query cannot decrypt
  files, because the ciphertext is a different column it does not select.
- Decryption happens one row at a time, in the request that needs it. A transcript is opened page
  by page (the existing `LIMIT` and `OFFSET`), never as a whole run.
- The migration (§11) streams batches of N rows (default 200), each batch in its own
  transaction. It never holds a table in memory.
- Part 2 adds the new code paths to `scripts/memory-budget.sh`. No new threads: re-wrap and
  migration run as ticks of the existing worker.
- **Python bytes cannot be zeroed.** A data key, or a decrypted value, is an immutable `bytes`
  object. It stays in the process's memory until the cache drops it and the garbage collector
  frees it, and its pages may stay mapped until they are reused. A memory dump of a running API
  or worker can therefore hold recent data keys and plaintext. This is accepted: encryption at
  rest protects the stored bytes, not the live process (§2).

**Latency.** The step boundary target (BOSSAPP-1507: p50 < 250 ms) is not at risk:

- A step write costs one seal, about 0.1 ms.
- The run's data key is cached after the first step.
- A provider call happens only on a cache miss, and at most once per run per process.

Part 2's PR carries before and after numbers from the latency budget script.

## 7. Master key providers

There is one interface (`key_providers.MasterKeyProvider`) with the methods `current_key_id()`,
`key_ref()`, `wrap(dek, aad)`, `unwrap(wrapped, aad)` and `health()`. The provider is chosen by
`BOSS_RUN_DATA_KMS`.

| Provider | Config (environment only; credentials read at use, never stored) | `master_key_id` | Mint a new key from BOSS |
| --- | --- | --- | --- |
| `file` (default) | `BOSS_RUN_DATA_KEYRING_DIR` (default `/var/lib/boss/identity/run-data-keys`, on the identity volume; a separate volume is recommended, §10). Files `<kcv>.key`, 0600, in a directory not writable by group or others; anything looser is refused | `file:<kcv hex>` | yes: a new file, O_EXCL |
| `vault-transit` | `BOSS_RUN_DATA_VAULT_ADDR` (falls back to `BOSS_VAULT_ADDR`); `BOSS_RUN_DATA_VAULT_TOKEN_FILE` (preferred) or `_TOKEN`; `_KEYS` (`mount/name`, a list) or `_TRANSIT_MOUNT` (`transit`) + `_KEY` (`boss-run-data`); `_NAMESPACE` | `vault-transit:<mount>/<name>:vN` (from the `vault:vN:` prefix) | yes: Transit `keys/<name>/rotate` |
| `aws-kms` | `BOSS_RUN_DATA_AWS_KMS_KEY_ID` (ARNs or aliases, a list); `AWS_REGION`; the default credential chain (instance role or IRSA) | `aws-kms:<key ARN>`: from DescribeKey at registration and rotation, from Encrypt's `KeyId` at each wrap. AWS's automatic rotation is transparent; a retargeted alias shows up as a new ARN and is re-wrapped | no: create a key in AWS, then rotate with `--key-ref` |
| `gcp-kms` | `BOSS_RUN_DATA_GCP_KMS_KEY` (`projects/…/cryptoKeys/K`, a list); metadata-server identity | `gcp-kms:<…/cryptoKeyVersions/N>`, the version the canary's wrap used | no: the primary version is set in GCP, and BOSS follows it |
| `azure-keyvault` | `BOSS_RUN_DATA_AZURE_KEY_ID` (`https://<vault>.vault.azure.net/keys/<name>`, a list); managed identity (IMDS) | `azure-keyvault:<kid with version>`, the version the canary's wrap used | no: a new version is created in Azure, and BOSS follows it |

**Where credentials may go.** The configuration decides; the database never does.

- Each key setting is a comma-separated list. The first entry is the key that new data keys use.
  The others stay allowed for unwrapping until a rotation has drained them.
- A registry row's `key_ref`, and a row's `master_key_id`, are used only when they match a
  configured key. Anything else is refused (`key_not_allowed`) before any request is made, so
  no token is fetched and nothing is sent:
  - **Azure:** the `kid` must have the configured vault host, `https`, and the configured key
    name; only the version may differ.
  - **Vault:** a key ref is one `mount/name` pair of safe path segments, and the token goes only
    to the configured address. The address must be `https`. Plain `http` is accepted only for a
    loopback host (`127.0.0.1`, `::1`, `localhost`), or with the explicit opt-in
    `BOSS_RUN_DATA_VAULT_ALLOW_HTTP=1`, because the token and every data key would otherwise
    cross the network unencrypted.
  - **AWS:** the ARN must be allowed. An ARN is allowed when:
    - a configured ref resolves to it now. BOSS asks again, at most every 10 s, when it meets an
      unknown ARN, so an alias retargeted while BOSS runs keeps working without a restart;
    - this process's own Encrypt under a configured ref returned it;
    - the registry records it for a configured ref. Each `run_data_master_keys` row keeps the
      ref and the ARN that BOSS observed it resolve to, so rows under an alias's old key stay
      readable after a restart until they are re-wrapped.
  - **GCP:** the key must be configured; the token only ever goes to `cloudkms.googleapis.com`.
- HTTP redirects are never followed, so a server cannot forward the bearer.

- The cloud providers use REST: GCP and Azure through urllib with an injectable transport, and
  AWS through boto3, which is already a dependency.
- A version that changes on the provider's side is followed automatically: Transit `rotate`, a
  new GCP primary version, a new Azure version or a retargeted AWS alias. On the next wrap the
  provider names a newer version. The writer registers it as `pending`; it never switches the
  registry inside its own transaction (§9, lock order). The next registry change (a re-wrap
  batch, boot, or a rotation) promotes it to active and the old key to retiring, and the re-wrap
  then moves the old rows.
- **The canary.** Before a key is registered or rotated to, BOSS wraps and unwraps a throwaway
  key. It also checks that an unwrap under a different AAD is refused, on every provider that
  binds an AAD. The id registered is the one that wrap really used, so a versioned provider
  never leaves an unversioned phantom row.
- **Testing.** The file provider and the Transit provider are tested end to end, with Transit
  against a faithful fake of its API. The cloud providers are tested against fakes of their
  APIs only. No cloud calls are made and nothing is spent.

## 8. Errors and what never leaks

- Errors carry a stable `code`: `unwrap_failed:http_400`, `binding_mismatch`,
  `canary_failed:unreachable:…` and so on. They also carry the provider kind, whether the
  failure is transient, and whether it is **row-specific** (§12). They never carry a key, a token, a request or response body, or a cloud
  error message. The AWS mapping drops botocore's message on purpose.
- Every provider class defines `__repr__` without material. `WrappedKey.blob` and `DataKey._key`
  are `repr=False`.
- `key_providers.py` has no logging at all, enforced by a test. `run_data_keys.py` logs at first
  use, and at every boot while the keyring sits on the backed-up volume (§10). It names the
  keyring directory or a key's id, never a key.
- Every module outside the two key modules sees provider failures only as `RunDataKeyError`,
  including a provider the configuration cannot build.
- Credentials are never read from the database or written to it. They are not cached, except a
  metadata-server access token, which is kept in memory until a minute before it expires.
- Key material never goes into env dumps. The file provider reads from a file, not from the
  environment. Part 2 adds `BOSS_RUN_DATA_*TOKEN` to the redaction list of `boss doctor` and the
  support bundle.

## 9. Rotation and the runbook

Rotation re-wraps **data keys**, not data. A run's values are never re-encrypted. There is one
small row per run, so rotating an install with 100,000 runs is 100,000 unwrap/wrap pairs, about
2 minutes on the file keyring and a few minutes against a KMS. It never holds a long
transaction.

1. **`boss identity run-data-keys rotate [--to <provider>] [--key-ref <id>] [--mint]`**
   - Checks the target with a wrap/unwrap canary. A target that cannot unwrap what it wraps is
     refused before it becomes active.
   - Marks the old key `retiring` and the new one `active` under an advisory lock, and audits
     `run_data.master_key_rotated`. This takes milliseconds.
   - From this moment, new runs are wrapped under the new key. Old rows keep unwrapping under
     theirs, because each row names its version.
2. **`boss identity run-data-keys rewrap`** works in batches (default 200), each in its own
   transaction, with `FOR UPDATE SKIP LOCKED`.
   - **Resumable:** the rows still under an old key are the state.
   - **Unreachable or refusing provider:** the batch stops (`stalled`), marks nothing and loses
     nothing. Fix the provider, then run it again. A provider-wide refusal is not a row's fault:
     no permission, a disabled key, a key file gone, or a key the configuration does not allow.
   - **A row the old key cannot open:** this means a row-specific failure: the binding does not
     match, or the provider refuses this blob under this AAD. The row gets `rewrap_error`,
     `run_data.decrypt_failed` is audited, and the row is not retried in a loop.
   - **`rewrap --retry-errors`** clears the marks and tries those rows again, for example after
     a key file is restored. It is audited as `run_data.rewrap_retried`.

   Part 2 also runs it as a worker tick while a rotation is in progress.
3. **`boss identity run-data-keys retire`** marks a retiring key `retired` once no row needs it,
   and audits `run_data.master_key_retired`.
4. **`boss identity run-data-keys status`** shows each key's provider, state (`pending`, `active`,
   `retiring` or `retired`), data key count and error count. It also shows how many rows are
   still to re-wrap, and its warnings. It shows ids only.
5. **`boss identity run-data-keys backup-keyring --out F`** writes the file keyring to a tar
   (0600, never overwritten) for the keyring's own backup step (§10). It is audited as
   `run_data.keyring_exported`.

**Lock order.** One order everywhere, so nothing deadlocks and nothing is retired under a
writer:

- A writer of data keys (creating one, or re-wrapping one) holds the **active master row FOR
  SHARE**.
- A registry change (rotate, promote) takes the advisory lock, then the **active row FOR
  UPDATE**, then the others. A rotation makes its provider calls (the mint and the canary)
  BEFORE it takes any lock, then locks and re-checks. If another rotation won in the meantime it
  stops with `rotation_raced`. New runs are therefore never blocked for the length of a provider
  call; `test_a_rotation_holds_no_lock_while_it_asks_the_provider` holds this.
- Retire takes the advisory lock, then the **retiring rows FOR UPDATE**, and checks in a new
  statement.

So a rotation waits for in-flight writers, and a key cannot become retiring, or retired, while a
row is being written under it. `test_a_key_is_never_retired_while_a_row_is_being_written_under_it`
holds this with two connections.

**Runbook**

- **Routine, file keyring, yearly or on staff change:**
  1. `rotate --mint`
  2. `rewrap`
  3. `status`, until `to_rewrap` is 0
  4. `retire`
  5. Keep the old key file until the last backup taken before the retirement has expired (§10).
     Then delete it.
- **Moving to a KMS:**
  1. Configure the provider's credentials.
  2. `rotate --to aws-kms --key-ref arn:…`
  3. `rewrap`
  4. `retire`

  The file keyring is needed only until the retirement, plus the backup window.
- **Suspected key compromise:**
  1. `rotate`, then `rewrap` at once.
  2. Revoke or disable the old key at the provider as soon as `status` shows it drained.
  3. If the data itself may have been read, rotation does not help: a stolen data key stays valid
     for its run. The response is to shred the affected runs' data keys (§10).
- **Revocation by the customer** (they disable the KMS key): all run data becomes unreadable.
  This is the intended kill switch (§12).

The vault's own `rotate-master-key` is unchanged. Moving the vault KEK onto these providers is a
follow-up (§14, question 6).

## 10. Backup and restore

- **The file keyring.** By default it lives on the identity volume, next to the vault's
  `master.key`. `scripts/install/backup.sh` already archives that volume with the database, so
  a default backup restores cleanly. The flip side is that a stolen backup holds both the key and
  the data.
  - **R20:** BOSS warns about this always, at every boot and in every `status`
    (`keyring_stored_with_backups`), not only for installs with several people.
  - **The fix:** set `BOSS_RUN_DATA_KEYRING_DIR` to a separate volume. That volume is not part of
    the database backup. It has its own backup step, `run-data-keys backup-keyring --out F`,
    whose output is stored apart from the database backups.
  - **Done in PR C.** The compose install mounts the keyring from its own volume,
    `boss_community_run_data_keys`, at `/var/lib/boss/run-data-keys`. The image creates that
    directory owned by `boss`, mode 0700. `backup.sh` never archives the volume: it records the
    master key ids and providers in the manifest, and warns when the file keyring needs its own
    backup.
  - `scripts/install/backup-run-data-keys.sh --out DIR` writes a 0600 tar of the key files. It
    refuses a directory inside the database backups or the checkout. `--restore FILE` puts the
    keys back, after checking the archive holds nothing but `<16 hex>.key` files.
  - `restore.sh` says what a restored database needs: the keyring backup, or the same KMS key.
  - **Opt-in** (decided 2026-11-29). Compose leaves `BOSS_RUN_DATA_ENCRYPTION` empty, so an
    upgrade never makes a restore depend on a separate keyring backup. Compose forwards every
    `BOSS_RUN_DATA_*` setting to the api and the worker. Separating key and data completely is
    what a KMS provider is for.

**Turning it on (the runbook)**

1. Choose where the master key lives:
   - **The file keyring (the default).** The key lives on the `boss_community_run_data_keys`
     volume.
   - **A KMS.** Set `BOSS_RUN_DATA_KMS` (`vault-transit`, `aws-kms`, `gcp-kms` or
     `azure-keyvault`) and that provider's key setting (§7).
2. Set `BOSS_RUN_DATA_ENCRYPTION=on` in `.env`, then run `boss restart`. The first build or trace
   creates the key. The worker's idle path seals existing rows in the background, 200 every
   5 minutes. `boss identity run-data-keys status` shows the progress.
3. **The backup step this adds, for the file keyring only:** after every key change, and at
   least once after turning encryption on, run
   `scripts/install/backup-run-data-keys.sh --out <a place apart from the database backups>`.
   `backup.sh` reminds you on every run. A restore needs that file
   (`backup-run-data-keys.sh --restore FILE`), or a start with `BOSS_RUN_DATA_METADATA_ONLY=1`.
   With a KMS there is no extra step: the KMS keeps the key.
4. **Turning it off again** stops new seals. Sealed rows stay readable, and each one is written
   back as plaintext on its next write (§5.4).
- **A KMS provider.** The backup holds only wrapped keys. Restoring needs the same KMS key, or a
  version of it that is not destroyed. `restore.sh` checks that the restored
  `run_data_master_keys` are reachable (a `health()` and canary of the active key) before the API
  starts, as it already does for the vault's KCVs. The backup manifest records the provider and
  the `master_key_id`s, never material.
- **Rotation and backups.** A backup taken before a rotation needs the old key. Retiring a key in
  BOSS does not destroy it. The runbook says to keep it, or not to destroy the KMS version, for
  the backup retention window. `status` lists retired keys with their `retired_at` for this.
- **Crypto-shredding.** Deleting a run's or a project's `run_data_keys` rows makes their data
  unreadable in the live database at once. A backup taken before the delete still holds the key
  rows, so the data stays readable from that backup until it ages out of the retention window. Project delete does this already, because the table has `project_id`. Part 2 makes
  "delete a run" shred its key.

## 11. Migrating existing plaintext rows

This is a worker tick, `run_data_migrate`, gated by `BOSS_RUN_DATA_ENCRYPTION=on`. It works one
table at a time, in the order of §4.

1. Select up to N rows (default 200) where `<col>_enc IS NULL` and the plaintext column is not
   reduced, ordered by id, `FOR UPDATE SKIP LOCKED`.
2. For each row: get or create the scope's data key, seal, write `_enc` and the meta, and reduce
   the plaintext column to its metadata, all in the same `UPDATE`. One batch is one transaction.
3. It is resumable: the state is the rows. It is restartable at any time and safe to run beside
   live traffic, because the live writers already write sealed values once encryption is on.
4. **Progress:** `status` shows rows left per table, and the tick runs below the heavy slot's
   priority.
5. **The window of mixed reads:** a reader opens `_enc` when it is set, and otherwise reads the
   plaintext column. This dual read is removed after a release in which the migration has
   completed. A test then asserts that no plaintext remains.
6. **Space:** the old plaintext bytes are freed by autovacuum. `VACUUM FULL` is never needed
   online. Part 2's notes say that the WAL and old backups still hold plaintext until they
   expire.

## 12. Failure modes

| Situation | Writes | Reads |
| --- | --- | --- |
| KMS unreachable, data key cached (an active run) | Continue: the seal needs only the cached key | Continue |
| KMS unreachable, new run | The run's first sealed write fails with `wrap_failed:unreachable` (transient). The step is retried with its normal backoff, and the run shows **Waiting: key service unreachable**. It never writes plaintext | Metadata pages work. Opening content shows "Content unavailable: the key service is unreachable" with `boss doctor` as the fix, not a 500 |
| KMS refuses (key disabled, permission removed, a key not allowed) | As unreachable, but not transient: the run is blocked, and `vault`-style refusal text names the fix. Provider-wide: a re-wrap stalls and marks no row | Content refused, with the reason. One `run_data.decrypt_failed` per refusal kind, not one per row |
| Key file missing (file keyring) | `ensure_active_master_key` refuses at boot (`master_key_file_missing`), like the vault's A53 | Same: the API does not start rather than serve unreadable runs. The recovery flag `--metadata-only` starts it with content reads refused, so an operator can see the runs while restoring the key (§14, question 5) |
| A row whose binding fails, or a blob the provider refuses under this AAD | n/a | Row-specific: that run's content is refused and audited, and a re-wrap marks the row. Other runs are unaffected |
| Rotation halfway | Unaffected: new runs use the new key | Unaffected: each row names its key |

The rule everywhere: **no plaintext fallback, and no silent empty content.** A refusal is
visible, explained and audited.

## 13. Permission and audit for decrypted reads (Part 2)

- **A new permission, `run_content:read`.** It is separate from `run:read`, which keeps the run
  list, status, timings, costs and metadata.
  - It is granted by default to Owner, Admin and Operator, and to the agents' own run tokens for
    their own run, through their passports.
  - It is not granted to Viewer, to a read-only service account, or to the monitoring keys.
  - It goes through `identity/authz.py` and the generated permission catalogue, like every other
    permission.
- **Every decrypting read is audited.** The event is `run_data.decrypted`, in the security stream
  of the audit log, which is append-only and HMAC-chained. It records the actor, the scope, the
  table and column, and the request id. It never records the content.
  - **Volume control:** one event per actor, scope and column per 10 minutes, coalesced with a
    count. A transcript page view does not write 200 rows.
- **Agents.** A run decrypting its own data inside the worker is not audited per value, which
  would be write amplification. Decrypting another run's data is: a reviewer reading a build's
  diff, or a recovery agent.
- **Export and support bundles** include only metadata unless the exporter holds
  `run_content:read`. That export is audited too.

## 14. Decisions on the review questions

The security review answered the seven questions, and these answers are adopted. The operator
then decided question 2 differently (see below).

1. **`inherited_design.plan` is encrypted.** Lists show `plan_ok` and `source`; the build page
   decrypts the plan for one run.
2. **Search across runs is kept: transcripts and briefs are not encrypted in this version.**
   The operator decided this on 2026-11-29 (§2, §5.3). There is no blind index. Turning on
   `BOSS_RUN_DATA_ENCRYPT_TRANSCRIPTS` later would make search inside them run-scoped only,
   unless a blind index is added.
3. **Compress `finalize_files_enc` only.** It is zlib level 1 before sealing, inside the seal
   format version. Trace payloads are not compressed. Compressing them would let the
   ciphertext length show how well attacker-influenced and secret data compress together
   (CRIME-style); padding them to size buckets instead is a later option.
4. **`trace_payloads.sha256` becomes an HMAC.** The key is a per-install key derived with HKDF
   (label `BOSS-RUNDATA-TRACE-DIGEST-v1`) from the active master key's provider. On the file
   keyring it is derived from the key. On a KMS it is a data key of its own, wrapped like any
   other with scope `install`. A plaintext digest would let anyone confirm a guess of a small
   payload.
5. **A missing key refuses boot**, for parity with the vault's A53. There is an explicit
   recovery flag, `--metadata-only` (`BOSS_RUN_DATA_METADATA_ONLY=1` for the API). It starts the API with every content read and
   sealed write refused, and a banner, so an operator can see runs while restoring the key. It
   never decrypts and never writes plaintext.
6. **The vault's master key moves behind these providers as a follow-up**, after questions 2
   and 4 are built. Its boot check and its single-transaction rotation then need the same batch
   re-wrap.
7. **No per-project master keys in v1.** If they come later, the master key id joins `key_aad`,
   so a data key cannot be moved between master keys.

## 15. Part 1 deliverables (this PR)

- This design.
- `identity/key_providers.py`: the interface and the five providers.
  - The file keyring and Vault Transit are complete. AWS, GCP and Azure are complete against
    their APIs and tested with fakes.
  - Credentials go only to configured keys (§7).
  - The failure taxonomy: unavailable, provider-wide denied, or row-specific refused.
  - The file keyring checks permissions and reloads.
  - `export_keyring`.
- `identity/run_data_keys.py`:
  - per-scope data keys
  - the binding tag
  - seal and open
  - the bounded cache
  - first-use registration, from the canary's versioned id
  - the canary, with a negative AAD probe
  - rotation (`rotate`, `rewrap_batch`, `rewrap_all`, `retry_rewrap_errors`, `retire_drained`)
  - `pending` provider-side versions and their promotion
  - the lock order of §9
  - an audit in every org, and late audit of a registration made before any org existed
  - `status` with warnings
- The tables `run_data_master_keys` and `run_data_keys`.
- The audit events `run_data.master_key_registered`, `.master_key_rotated`,
  `.master_key_retired`, `.decrypt_failed`, `.rewrap_retried` and `.keyring_exported`.
- `boss identity run-data-keys status|rotate|rewrap [--retry-errors]|retire|backup-keyring`.
- `engine/tests/test_run_data_keys.py`.

Nothing reads or writes run data through these yet. Part 2 wires the columns in the order of §4,
starting with the enforcing grep test of §5.

## 16. Security review findings (part 1) and what changed

| # | Finding | Change |
| --- | --- | --- |
| 1 | High: Azure unwrap sent the managed-identity bearer to any `kid` URL in the database | A `kid` must match the configured https host and key name. Every provider's database-supplied key or URL must match the configuration (§7). No redirects |
| 2 | High: provider-wide refusals marked every row `rewrap_error`, with a critical event per row | Row-specific failures are told apart from provider-wide ones. Only row-specific failures mark a row; provider-wide failures stall the batch. Added `rewrap --retry-errors` |
| 3 | Medium: AWS stored an alias, not the key ARN | `master_key_id` is the key ARN, from DescribeKey and from Encrypt's `KeyId`. A retargeted alias is followed |
| 4 | Medium: a key could be retired while a row was written under it | Writers hold the active master row FOR SHARE, and retire locks retiring rows FOR UPDATE. Provider-side versions go `pending`. There is a two-connection test |
| 5 | Medium: `KeyProviderMisconfigured` escaped the error contract | Every provider failure maps to `RunDataKeyError`, building the provider included. A re-wrap stalls instead of crashing |
| 6 | Low: only the first org audited | Every org is audited. A registration made before any org exists is audited late, once |
| 7 | Low: phantom unversioned rows on GCP and Azure; Azure `health()` checked nothing | Registration uses the id of the canary's wrap. Azure `health()` reads the key |
| 8 | Low: file keyring modes, deleted keys, no negative canary, R20 | Loose modes are refused and the keyring reloads every 30 s. The canary has a negative AAD probe. R20 warns always, and there is a separate keyring volume with its own backup step |

Re-review:

| # | Finding | Change |
| --- | --- | --- |
| 1 | Medium: the AWS allowed-ARN set was resolved once per process. A retargeted alias then broke new runs until a restart, and after a restart it stalled the re-wrap of the old rows | An unknown ARN re-resolves the configured refs (at most every 10 s). The ARN from the process's own Encrypt is allowed. The registry's ref → ARN record keeps the old ARN readable after a restart. Tested for both cases |
| 2 | Low: rotation held the active row FOR UPDATE across the provider calls | The mint and canary run before any lock, then the registry is locked and re-checked |
| 3 | Low: the key-id patterns used `$` | `fullmatch` everywhere |
| 4 | Low: Vault over plain `http` | Refused unless the host is loopback or `BOSS_RUN_DATA_VAULT_ALLOW_HTTP=1` is set |
