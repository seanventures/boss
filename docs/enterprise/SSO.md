# Single sign-on (OIDC and SAML)

How an enterprise signs its people into the BOSS console and API through its own identity
provider, maps IdP groups to BOSS roles, provisions and deprovisions people, and keeps an
Owner's way in when the provider is down. This page is the enterprise summary; the step-by-step
setup lives in [Sign-in setup](../community/SIGN_IN_SETUP.md) and the operator's reference in
[Identity administration](../community/IDENTITY_ADMIN.md).

## What BOSS supports

| Capability | How |
| --- | --- |
| OIDC sign-in | Any OIDC provider (Okta, Entra ID, Keycloak, Google Workspace, generic). Authorization code + PKCE, `state`/`nonce` bound to the starting browser, id_token verified against the provider's JWKS with asymmetric algorithms only (`none` and HS\* are refused whatever is configured). |
| SAML 2.0 sign-in | SP-initiated by default; IdP-initiated (a dashboard tile) is a per-provider opt-in (`allow_idp_initiated`), still signed, audience-checked and replay-protected. SP metadata at `/saml/v2/metadata`, ACS at `/saml/v2/acs`. |
| Social sign-in | GitHub (OAuth2), Google, Microsoft, Apple presets. |
| MFA | BOSS asks for its own second factor, or trusts the IdP's (`trust_idp_mfa`, AMR/AuthnContext checked). IdP re-authentication can satisfy BOSS step-up (`purpose=reauth`, `max_age=0`). |
| Logout | RP-initiated logout to the IdP, and OIDC back-channel logout from it (logout token verified like an id_token). |
| SCIM 2.0 | Users and Groups, per-provider bearer keys, deprovisioning included. |

Identity is keyed on **(provider, issuer, subject)** only. An email address never signs anyone
in by itself, and an email that already belongs to a BOSS account is never silently taken over
(the one exception, `link_verified_domain_accounts`, is per-provider, off by default, limited to
domains the admin listed, and every use is an `sso.link.auto` audit event).

## IdP group → BOSS role mapping, per org

Roles come from the IdP in two hops, each visible and audited:

1. **IdP group → BOSS group.** Each provider has group mappings
   (`identity_provider_group_mappings`): an external group name (from the provider's `groups`
   claim, a SAML attribute, or a SCIM group) → a BOSS group. Console: the provider's **Sync**
   sheet; SCIM groups appear under **Identity › Groups**.
2. **BOSS group → role.** A group carries role bindings (Owner, Admin, Operator, Viewer,
   Auditor, or a custom role), at org or project scope. Binding a role to a group requires the
   caller to hold everything that role grants (no privilege escalation by mapping), and binding
   Owner requires `owner:assign`.

On every SSO sign-in BOSS syncs the memberships this provider manages: a mapped group the IdP
now sends is added (`source=oidc`), one it no longer sends is removed, and an unmapped group
grants nothing. Membership changes bump the org's identity epoch, so the person's **very next
request** is evaluated with the new roles — an older session does not keep the old access.
Proven end to end (mock IdP, real enforcement point, real PDP) by
`apps/api/tests/test_identity_fxd_idp_groups.py`.

Guard rails: an IdP-sourced membership is read-only in BOSS (change it at the IdP); a group sync
or SCIM removal that would strand the org without an active Owner is refused and audited
(`group.member_removed` with outcome `denied`, reason `last_owner`).

## JIT provisioning and deprovisioning

**Provisioning.** Someone unknown to BOSS gets an account on first SSO sign-in when any of these
holds, in order: an open invitation for their **verified** email (claimed only when the provider
is authoritative for that domain); the provider's JIT rule (**Create people on first sign-in**,
`jit_mode=domain`, for the provider's listed domains); or self sign-up where an Owner enabled it.
A JIT-created person has **no roles** until a mapped group or an admin grants one — provisioning
never grants access by itself. SCIM-provisioned people are linked to their IdP identity on their
first verified SSO sign-in.

**Deprovisioning.**

- *Dropped from a group:* the next sign-in removes the membership, and the epoch bump cuts the
  access out from under existing sessions immediately (see above).
- *Dropped from the application / deactivated at the IdP:* with SCIM, the deactivation disables
  the BOSS account and ends its sessions at once (`scim.user.deactivated`). Without SCIM, the
  person can no longer sign in through the IdP; under **Enforce SSO** (below) that is the only
  door, so access ends with their current session. For immediate effect without SCIM, disable
  the person in **Identity › People** — connect SCIM where you need IdP-driven, immediate
  deprovisioning.
- SCIM may only manage people it provisioned, unless the operator opts a provider into
  `scim_adopt_existing_by_domain` (never Owners or Admins).

## Enforce SSO, and the break-glass that survives it

**Require it for domains** (`enforce_sso`) makes the provider the only way in for emails in its
domains: passwords, email links/codes and other providers are refused (`sso_required`), checked
at one choke point for every first factor.

Two break-glass paths keep an **Owner** able to sign in when the IdP is down, misconfigured, or
hostile — and nobody else:

1. **An Owner's passkey** still signs in under Enforce SSO.
2. **The host shell**: `boss identity recover-owner --email <owner>` (root on the BOSS host;
   never reachable over HTTP or MCP) assumes compromise — it removes the Owner's second factors,
   ends their sessions, revokes their personal API keys — and prints a single-use, 15-minute
   sign-in link that works under Enforce SSO. Every use is an `owner.recovered_by_host` audit
   event. An Admin's ordinary reset link is refused for an SSO-enforced domain.

Proven by `apps/api/tests/test_identity_sso_every_session_path.py`
(`test_host_recovery_is_the_owner_break_glass_under_enforce_sso`) and
`engine/tests/test_identity_audit_recovery_is_host_only.py`.

## What is tested, against what

All SSO tests run against **in-process mock IdPs** — no external party is contacted:

| Area | Tests |
| --- | --- |
| OIDC happy paths and every adversarial variant (state, nonce, PKCE, alg, issuer, audience) | `apps/api/tests/test_identity_authn_sso.py`, `test_identity_okta_sso.py` |
| SAML (signed assertions, signature wrapping, audience, replay, destination) | `apps/api/tests/test_identity_authn_sso.py` (the SAML section, against an in-process mock SAML IdP), `test_identity_int_a_saml.py` |
| Group → role mapping grants and revokes access over HTTP, OIDC and SCIM | `apps/api/tests/test_identity_fxd_idp_groups.py` |
| SCIM people sign in by SSO; adoption and deprovision rules | `apps/api/tests/test_identity_r2_scim_people_sign_in_by_sso.py` |
| Every session path under Enforce SSO, including the Owner break-glass | `apps/api/tests/test_identity_sso_every_session_path.py` |
| Browser-level OIDC flows | `tests/e2e/oidc/` |

## Audit

Every SSO event is in the security audit log (hash-chained, exportable — see
[Audit export](AUDIT-EXPORT.md)): `sso.login`, `sso.link`, `sso.link.auto`, `sso.unlink`,
`sso.provider.created/updated/deleted`, `sso.logout.backchannel`, `scim.user.*`, `scim.group.*`,
`group.member_added/removed`, and every refused sign-in with the reason. SAML assertions, ID
tokens and client secrets are never logged; provider secrets live in the vault.
