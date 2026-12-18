# Service onboarding for Vigil

**Design for review · 17 December 2026**

A service team should be able to change its availability definition, Jira mapping or log location in one place. An operator should be able to select that service, choose a dashboard and week, and see which evidence Vigil can collect before starting the task.

## Reuse the current building blocks

Keep one anomaly engine and one set of governed MCP connections per Operations project where the access policy permits sharing. Give each onboarded service a versioned **service skill** built on the existing `health_model` skill kind. A metric profile translates an upstream API into series. A service skill describes what those series mean for a particular service. Ten services using the same Grafana and Jira installations can share both connectors while selecting different panels, ticket scopes and authorizations.

Vigil already supports versions, review and repository-backed imports in `engine/boss_engine/vigil/skills.py`. Tasks already resolve skill references into the saved run scope in `tasks.py`; one task can consume multiple signal sets. Root Cause already selects investigation context by service in `rootcause.py`. There is an important gap in `impact.py`: the ticket reader iterates over every attached skill with a Jira mapping, and other paths combine ticket selectors. A combined run needs service-specific filtering and coverage accounting before it can safely report counts for multiple services. Multiple signal sets alone do not provide that isolation.

## First increment — one service per task

Start with one reviewed skill, one explicitly identified service, and any number of that service's compatible signal sets. Reuse an existing Operations MCP registration. Bind each evidence source to a connector ID within the project. Keep internal IDs, URLs, queries, repository paths, taxonomy and names in the enterprise deployment. The portable schema, UI and tests belong in BOSS.

| Skill section | What the service owner supplies | What the operator sees when absent |
| --- | --- | --- |
| Metrics and health | Signal sets, region and availability-domain labels, good and eligible events, exclusions, SLO target, sampling cadence | Collection can run. A missing availability definition leaves health unscored. Low sample coverage is displayed separately. |
| Incidents and customer impact | Project, severity and channel fields, region aliases, causing and impacted service values, incident interval and support-case references | Severity and upstream-operations incident totals are unavailable until a complete, correctly scoped search succeeds. A customer-impact claim needs an attributed case and matching metric evidence. |
| Root-cause evidence | Log namespace and example request-ID query, deployment feed, repository paths or runbooks, and which agents can read each | Findings retain measured timestamps and regions. Missing corroboration is named and the cause remains unverified. |
| Report output | Dashboard panel links, optional permitted image renderer, internal report destination and optional external publication destination | Stored-sample charts and Grafana captures carry distinct labels. Internal review can succeed even when external publication is unavailable. |

Use today's health-skill fields wherever possible. Additional connector bindings, evidence readiness and publication settings in the proposed console are future work. Keep destination and publication permission on the task. Keep credentials in the existing connector store. If several teams share a signal set, reference it; copying a dashboard or registering a second server introduces drift.

## How two services share the same installation

Consider Identity Data Plane and Load Balancing. Each team owns a separate skill and task. Both tasks can resolve an approved metrics connection and incident connection in Operations. Identity selects its dashboard and its own health definition. Load Balancing selects its own dashboards, ticket fields and customer-impact rules. A shared ticket queue requires a service discriminator. If that discriminator is missing, incident coverage for the affected service stays incomplete.

When the Identity owner supplies its Jira mapping, they can submit a new Identity skill version, validate it against a known ticket and an out-of-scope ticket, and promote it. A completed Identity run retains its original evidence and skill version. Load Balancing requires no configuration change. If the two teams need different identities or data-access policies, bind different connector instances in their service configurations.

## Console

Place **Service skills** in Vigil's existing Health models view. Each row shows service, owner, active version, last verified date and readiness for Metrics, Health, Incidents and RCA. Opening a row shows the bindings, their last successful check, a link to the relevant connector, and a diff against the active version. Reuse the existing draft, live-validation and review screens.

In **New task**, select Service → Dashboard or signal sets → Regions and week → Review. Preselect the approved service skill and show its version. The review screen should distinguish three cases:

| Preflight result | Example | Run behavior |
| --- | --- | --- |
| Required input failed | The Validator can list dashboard panels but cannot fetch a finite series in the chosen scope | Block the full run, show the failing check and the recorded reason. Offer the existing preview. |
| Optional evidence unavailable | Jira account connected but agent read refused; rendering capability missing | Identify the affected report section and let the operator run a metrics-only report if the task allows it. |
| Verified empty result | All incident pages read for the exact project, time, severity and service filter; zero matching rows | Display zero with the scope and check time. Preserve the receipt. |

Reuse existing provider sign-in and standing Vigil delegation. Recheck the effective tool grant for the task's execution identity, including scheduled runs. Probing from an administrator's browser gives a different answer. A changed skill cannot grant access. A revoked grant stays revoked.

## Agent and report contract

1. **Scope** resolves the approved skill version, service ID, dashboard UIDs and signal-set versions, region labels, time range, effective connector bindings and evidence requirements. Save the resolved inputs with the run. Make any version change visible before the next scheduled run; reruns of a past report should offer its original version first.
2. **Collect and Detect** reads metrics through governed MCP, records sample coverage per service, region and signal, and runs deterministic detection. Default a weekly comparison to the report week plus one baseline week for this template. Record missing series and missing days.
3. **Validate** confirms the signal from recorded samples or an approved alternate source. Reconcile in both directions: every significant finding gets an incident lookup, and every scoped Sev2 or customer filing gets a metric lookup for the relevant time and region. Keep unmatched incidents visible. Record pagination completeness and distinguish a failed lookup from a verified empty result.
4. **Root Cause** uses the configured model on selected findings within the budget. Pass only the skill and evidence for the affected service and region. Give observations, hypotheses, corroborating evidence, competing explanations and the next useful check separate fields. Shared timing alone cannot establish customer impact.
5. **Publish** groups repeated windows under each metric, preserves per-region evidence links and shows thresholds, health and evidence coverage separately. Record agent usage per step. External publication continues to use the task's destination and approval policy.

## Incremental rollout and acceptance

| Delivery | Acceptance check |
| --- | --- |
| 1. Pilot a service with existing health skills and a single-service task | Edit a draft and compare versions. Verify another service's report and a historical rerun retain their original definitions. Exercise missing SLI, denied Jira and genuinely empty Jira as three different cases. |
| 2. Add the service selector and execution-identity preflight | A new operator picks a service and a week. Verify dashboard read, a bounded sample, scoped Jira search, and optional logs/image renderer independently. Shared and personal connectors work. Opt-outs survive reload and scheduled execution. |
| 3. Isolate evidence for combined services | Two synthetic services share a Grafana and a Jira connector. Use identical panel titles and a common ticket queue. Verify each finding, count, evidence link and RCA stays within its service, even if one search fails. Reject ambiguous overlapping bindings before collection. |
| 4. Enable schedules and external publishing | Run the approved template twice for the same interval, preserve report history and prevent duplicate publication. Test a revoked grant and an unavailable optional source. Record tokens and time per step. |

For a first enterprise pilot, validate the existing metric path and one service owner's known incident end to end. Expand to a second service before enabling combined reports. Host access is optional throughout this sequence.
