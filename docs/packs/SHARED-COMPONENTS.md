# Shared pack components

A **shared component** is a part that more than one Solution Pack embeds, such as a customer
portal or a notification set. It lives in `packs/shared/<name>/`, beside the packs in
`packs/<name>/`.

A pack embeds a component's code into its own app, under the app runtime contract: web, API
and the pack app's own Postgres. A component never runs inside the BOSS engine.

Each component ships the following:

- **Overlay keys** in an `overlay-fragment.json`. The embedding pack merges them into its
  `boss-pack.yaml` `overlay_schema` (docs/packs/FORMAT.md). Every key carries a prefix of the
  component's name, so it never collides with the pack's own keys. After that, the onboarding
  agent customizes the component like any other part of the pack.
- **An interface the pack implements**, with a findings check the pack runs in its own tests.
  It also ships stubs for the packs that don't have their API yet.
- **Its own tables** in a `schema.sql`. The file is idempotent, and every table carries the
  component's prefix.
- **A README** that covers embedding, the API, security and tests. **Tests** that run in CI.

| Component | Used by | README |
| --- | --- | --- |
| `customer-portal` | disputes (banking), claims (insurance) | [packs/shared/customer-portal/README.md](../../packs/shared/customer-portal/README.md) |
