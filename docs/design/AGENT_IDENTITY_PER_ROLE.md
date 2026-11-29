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

## The merge is proposed; an Owner confirms it (`identity/agent_merge.py`)

The merge never happens by itself.

- **Proposal.** Boot (after the Passport upgrade) and the identity maintenance tick, every 10
  minutes, call `store_plan`. It writes the plan per role into `identity_agent_merge_plan`, with
  status `ready`, `deferred` or `excluded`, the canonical, the copies, the resulting ceiling and
  every difference.
- **Review.** Identity › Agents shows the plan. The review table lists every narrowing: abilities,
  "Starts others", "On its own", max depth, children and the external limit.
- **Confirmation.** The Owner clicks "Merge N copies", then "Confirm merge". Anyone else sees the
  button disabled, with the note "Only an Owner can merge agents".
- **Bound to the review.** The confirm, `POST /v1/identity/agent-merge {roles: {role_key: digest}}`,
  names each role by the digest of the plan entry shown. The digest covers the canonical, the
  copies, the ceiling, the rules, the external limit and the state.
- **Recheck under lock.** `apply` computes the plan again under `FOR UPDATE` on every principal it
  touches. If any confirmed role is no longer ready with the same digest, nothing merges and the
  API answers 409 `plan_changed` with the fresh plan, which the page shows for another review.
- **Audit.** The merge is audited as the Owner, and the identity epoch (`authz.bump_epoch`) moves
  in the same transaction.
- **Opt-out.** `BOSS_AGENT_MERGE=off` turns off both the plan and the merge, and stops new seats
  from attaching.

**Canonical.** The canonical is the seat with run history, else the one with a person's open grant,
else the oldest. An existing alias target wins, so later merges stay stable.

**Never merged.** These copies are genuinely different and keep their own identity:

- a seat born by a person, or a clone;
- a `custom` ceiling;
- a role binding, group membership or live API key;
- an active or suspended grant reaching past the identity's projects;
- a suspended or revoked copy;
- a seat an Owner has already split out.

A role whose copies sit on different preset labels, or on no preset, is `excluded` and listed for
the operator.

**Deferred.** A role is deferred if a live run credential stands on any of its identities, the
canonical included. Authz reads the ceiling live, so a run in flight never sees its ceiling change.

**Ceiling.** The ceiling is the role's current preset ∩ the union of the copies' ceilings, then grown
to the preset exactly as `_grow_to_preset` grows every preset Passport. It is never wider than the
preset. The next `upgrade_from_roles` therefore changes nothing, and the recorded differences
(`removed` and `added` per copy and for the canonical) stay true.

**Spawn rules.** `can_spawn` and `autonomous` are true only when every copy has them,
`allowed_children` is the intersection, `max_depth` is the minimum, and `external_ceiling` takes the
lowest level of each key.

**Duplicates.** Each merged principal is revoked as `merged into <id>`, with an
`agent.passport.merged_into` lineage event. Nothing is deleted. The alias row keeps a `snapshot`:
the copy's ceiling and rules, and the grants the merge rewrote.

**References.** Active and suspended grants are rewritten to name the identity, so a person can still
resume a suspended one. Closed grants are history and stay as they are. Passport `allowed_children`
are rewritten, and last runs fold into the identity.

**Unmerge.** An Owner can run `POST /v1/identity/agents/{id}/unmerge` from "Split out" on the
Passport page; each copy there is named with its project. While a live run stands on the identity or
on the copy, the split is refused with 409 `run_in_flight` and the page shows why. Grants made after
the merge for the split-out project alone move to the seat. A grant that also covers other projects
stays on the identity and is named in the answer for the Owner. The split also deletes the alias,
re-activates the seat's principal with its recorded ceiling and rules (or gives a never-principalled
new seat its own Passport), and names the seat again in the grants the merge rewrote. It moves the
epoch, writes `agent.passport.unmerged` on both identities, and records the seat in
`identity_agent_unmerged` so it is never proposed again.

**Project-less lookups.** A grant lookup that names no project never matches a project grant of an
identity that works in several projects (`grants.covers`, `spans_projects`). `db` is a required
argument of `covers` and `find_covering`; with no database, a project-less check fails closed.

## At the source

`_seed_agents` and `upgrade_from_roles` no longer mint a principal for a default seat whose role
already has an identity in the org. They write the alias row. If that identity is suspended, the new
seat is suspended with it: an org-wide suspend is never sidestepped by a fresh active identity. A
person-made or cloned seat gets its own identity, named `<Role> (<project>)` so it is never mistaken
for the default.

## Display and speed

`GET /v1/identity/agents?group=role` pages roles: each role is one card with its identities counted,
before or after a merge. Without `group`, `GET /v1/identity/agents` lists identities, not seats. Merged aliases are hidden, and each row says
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
