# Traceability report (Phase 3)

Obligation, control, evidence, attestation, exportable. Code: `engine/boss_engine/services/regulatory/report/`.

## Chain

`build_report(source, attestations, generated_at=, period=)` returns one row per obligation with its controls, each with evidence refs (`code`, `build`, `approval`, `test`, `document`) and its latest attestation. Row status: `complete`, `no_control`, `no_evidence`, `not_attested`, `exception`. Output is deterministic (sorted).

`source` is a `ChainSource` (`obligations()`, `controls_for(id)`, `evidence_for(id)`): the seam the obligations, mapping and gaps streams plug into.

## Exports

JSON (`to_json`), CSV (`to_csv`, spreadsheet-formula-safe cells) and a printable HTML page (`to_html`, escaped, print stylesheet).

## Signing

The audit export's signed evidence bundle is not on main (it lives on PR #667). `sign_report(report, sign_bundle)` takes a `sign_bundle(manifest_bytes) -> {alg, kid, signature}` seam and defaults to a SHA-256 manifest digest (integrity only, not authenticity). The bundle is a zip of `report.json`, `report.csv`, `report.html`, `manifest.json` (sha256 and size per file) and `manifest.sig`. `verify_bundle` checks offline. When #667 merges, pass a callable that signs with the org evidence key and a matching `verify_signature`.

## API

`GET /v1/regulatory/report?format=json|csv|html&period=` and `GET /v1/regulatory/report/bundle`, both `assurance:manage`, both audited (`regulatory.report.exported`).
