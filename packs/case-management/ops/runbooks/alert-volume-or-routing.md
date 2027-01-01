# Alert volume or routing looks wrong

**Fires on:** the `alert-volume-anomaly` Vigil task and `case-unrouted-alerts`.

1. Read the finding: inflow against its seasonal baseline, and the ingest files around it. A
   single oversized file usually means a duplicate upstream export.
2. A routing gap is fixed with a routing rule: Vigil proposes it through the Customization
   Agent as an overlay change, which a person approves.
3. A code defect (dedupe or mapping) becomes a governed BOSS code task, deployed and verified
   the same way as any other fix.
