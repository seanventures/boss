"""Enterprise Compliance & Assurance Evidence Pack HTTP API (Wave 5, v1.3.1).

Routes:
- ``GET /v1/enterprise/compliance-evidence`` — returns the live structured
  compliance evidence pack across SOC 2 Type II, ISO/IEC 27001:2022, and
  NIST AI RMF 1.0, together with live RBAC matrix telemetry, identity
  catalogue counts, and verified SHA-256 evidence digests.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query

from boss_engine.identity import P, Scope, permit
from boss_engine.services.compliance_evidence import (
    FRAMEWORK_ORDER,
    build_compliance_manifest,
    render_compliance_markdown,
)

router = APIRouter(tags=["enterprise-compliance"])


@router.get("/v1/enterprise/compliance-evidence")
@permit(P.ASSURANCE_READ, scope=Scope.org())
def get_enterprise_compliance_evidence(
    framework: Optional[str] = Query(
        default=None,
        description=(
            "Optional framework key filter: soc2_type_ii, iso_27001_2022, "
            "or nist_ai_rmf_1_0."
        ),
    ),
    include_markdown: bool = Query(
        default=False,
        description="Include the rendered Markdown report alongside the structured manifest.",
    ),
) -> dict[str, Any]:
    """Return the live structured enterprise compliance & assurance evidence pack."""
    manifest = build_compliance_manifest()

    if framework is not None:
        cleaned = framework.strip().lower()
        if cleaned not in manifest["frameworks"]:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Unknown compliance framework {framework!r}. "
                    f"Supported frameworks: {', '.join(FRAMEWORK_ORDER)}."
                ),
            )
        selected_framework = manifest["frameworks"][cleaned]
        selected_paths = {
            rec["path"]
            for ctrl in selected_framework["controls"]
            for rec in (
                *ctrl["implementation_modules"],
                *ctrl["proof_tests"],
                *ctrl["enterprise_docs"],
            )
        }
        selected_paths.add(manifest["rbac_matrix"]["path"])
        selected_paths.add(manifest["identity_catalogue"]["path"])
        response: dict[str, Any] = {
            **manifest,
            "frameworks": {cleaned: selected_framework},
            "artifacts": {
                k: v for k, v in manifest["artifacts"].items() if k in selected_paths
            },
        }
    else:
        response = dict(manifest)

    if include_markdown:
        response["markdown"] = render_compliance_markdown(manifest)

    return response
