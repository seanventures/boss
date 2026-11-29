# One agent identity per role per org

Ticket: BOSSAPP-1538. Status: built on `fix/identity-agents-list-fast`.

## The problem

Every project copies about 36 role agents from the spec pack. Each copy is a `roles` row with its
own `agent_id`, and both `identity/migration.py _seed_agents` and `passports.upgrade_from_roles`
make an agent principal and a Passport for every copy. On a laptop with 29 projects that came to
1,100 agent principals for 54 roles. Only one had ever run. Identity › Agents drew 1,100 cards that
looked the same ("Acceptance Agent · Acceptor · Seed Owner · 0 grants, last run never"), and the
list ran six queries per agent (the last-run one scanned every run credential), so it took over a
minute. The Identity Overview read the same list.

Product rule: every default agent is the same role with the same fundamentals. Copies differ only
by the skills and MCP servers assigned to them, or by what a user changed.

## Two layers, kept apart

* **Seat**: `roles.agent_id`, one per project and role. The agent world (fingerprint, version,
  `agent.born` and `agent.sealed` events, agent keys, A2A, knowledge attribution) keeps it as it is.
  Project-specific spec differences stay on `roles`.
* **Identity**: the agent principal and its Passport (ceiling, sponsor, spawn rules, grants, tokens).
  There is one per role per org.

`identity_agent_aliases (agent_id PK, canonical_agent_id, org_id, role_key, merged_at, reason,
differences)` maps a seat to its identity. A seat with no row is its own identity. We chose a
mapping table over rewriting `roles.agent_id`:

* `roles_agent_id_uq` and about 30 readers assume one roles row per `agent_id`.
* Audit and lineage rows name the old ids, and they must stay readable.

## Resolution: one choke point

`passports.identity_of(db, agent_id)` returns the canonical id. `runs.agent_for_role` already
carries every role-to-agent lookup that leads to authority: consent, captain and fixer authority,
run plane, workflow precheck, and the passport ceiling shown for a role. It now resolves through the
mapping, so tokens, grants and chains name the canonical identity. `agents/versions._ceiling` and the
`agent.passport.sealed` hook resolve the same way.

`passports.get(id)` stays literal and never redirects. A token whose subject or chain still names a
merged id meets a revoked principal and is refused with the existing `chain_inactive` /
`agent_inactive` codes. It is never silently re-pointed, because re-pointing could carry authority
across projects.

## The merge (`identity/agent_merge.py reconcile`)

The merge is idempotent and resumable. It runs once per pass, at the end of `upgrade_from_roles`
(boot, the claim, and consent's on-demand upgrade), and its locks are taken in `agent_id` order. For
each org and `role_key`, it groups the default seats: born by the spec pack or the system, not by a
person, and not a clone.

**Canonical.** It picks the seat with run history (`identity_agent_last_run`), else the one with
active person grants, else the oldest principal (`created_at`, then `id`). An existing canonical, one
already named in the aliases table, always wins, so later passes are stable.

**Never merged.** These seats are genuinely different and keep their own identity:

* a seat born by a person, or a clone;
* a Passport with `ceiling_preset = 'custom'`;
* a suspended or revoked principal;
* any identity role binding;
* an active grant whose `project_ids` reach past the seat's own project (rewriting it would widen);
* live credentials (unexpired, unrevoked, as subject or in a chain). The merge waits for the next
  pass, so an in-flight run is never cut.

**Passport.** The merge never widens. The canonical's ceiling becomes the intersection of the
merged ceilings:

* `external_ceiling` takes the lowest level for each key;
* `can_spawn` and `autonomous` are true only when all merged Passports have them;
* `allowed_children` becomes the intersection;
* `max_depth` becomes the minimum.

Every difference is written to `identity_agent_aliases.differences` and to an
`agent.passport.merged` lineage event on the canonical, which says what narrowed. The detail page
lists it so the operator can widen on purpose. `upgrade_from_roles` keeps growing a preset ceiling
to its preset, as it always has.

**Duplicates.** Each duplicate principal gets status `revoked` with the reason `merged into <id>`,
and an `agent.passport.merged_into` lineage event. Nothing is deleted. Its run credentials, audit and
lineage rows are untouched and read through its own name. The merge does not run the revoke cascade:
nothing live stands on a merged seat.

**References.** In active grants only, `agent_ids` and `allowed_children` are rewritten from alias to
canonical, de-duplicated, when the grant is scoped to the seat's own project. Inactive grants are
history and stay as they are. Passport `allowed_children` are rewritten the same way. Last-run rows
fold into the canonical (max).

## At the source

`_seed_agents` and `upgrade_from_roles` no longer mint a principal for a default seat whose role
already has an identity in the org. They write the alias row. A person-made or cloned seat gets its
own identity, named `<Role> (<project>)` so it is never mistaken for the default.

## Display and speed

`GET /v1/identity/agents` lists identities, not seats. Merged aliases are hidden, and each row says
how many projects it works in. The list is one page (limit 50, max 200, cursor) built from a fixed
set of batched statements: page, ceilings, grant counts, last run, totals, `by_role`, and projects.
It takes `q`, `role`, `project` and `status`, where status is active, suspended, revoked or
never_used. Last run is read from `identity_agent_last_run`, which is upserted wherever a run
credential is stored (`tokens._store_credential`, the only issuer) for the subject and every agent in
the chain, and backfilled once.

The detail page keeps lineage, now including the merged aliases, and adds the projects the identity
works in, per-project customisations (seat version and display name), and the merge differences.

The sponsor shown is the real principal. When the sponsor is the first Owner that the Passport
upgrade defaulted to, the card says so ("default sponsor, set when the Passport was made") and
offers Change sponsor. The Overview reads the list with `limit=12` and uses its totals.
