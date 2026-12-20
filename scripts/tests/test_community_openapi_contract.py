"""The Community HTTP contract (api/openapi.yaml) and its exporter.

Moved here from the retired Python Metatron TUI's tests (MT-11, BOSSAPP-1382): the contract is
written by scripts/export_community_openapi.py and read by the Rust `metatron` and MCP.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_the_community_contract_is_the_mounted_api():
    """api/openapi.yaml is written from the routes the Community API mounts, never by hand: a
    route added without it fails here, with the command that writes it."""
    if (ROOT / "api" / "openapi.community.yaml").exists():
        pytest.skip("the Enterprise source keeps the Community contract at openapi.community.yaml")
    if importlib.util.find_spec("fastapi") is None:
        pytest.skip("API dependencies are not installed")
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    env["PYTHONPATH"] = os.pathsep.join((str(ROOT), str(ROOT / "engine")))
    result = subprocess.run([sys.executable, "scripts/export_community_openapi.py", "--check"],
                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
                            check=False)
    assert result.returncode == 0, result.stderr[-600:]



_UPLOAD_DOC = {"paths": {"/v1/factory/attachments": {"post": {
    "requestBody": {"content": {"multipart/form-data": {"schema": {
        "$ref": "#/components/schemas/Upload"}}}}}}},
    "components": {"schemas": {"Upload": {"type": "object", "properties": {
        # both spellings of a binary field: FastAPI's newer contentMediaType and the older format
        "file": {"anyOf": [{"type": "array", "items": {
            "type": "string", "contentMediaType": "application/octet-stream"}}, {"type": "null"}]},
        "spec": {"type": "array", "items": {"type": "string", "format": "binary"}},
        "drive_source_id": {"type": "string"}}}}}}



def test_the_exporter_names_the_file_fields_in_either_spelling():
    exporter = _exporter()
    schema = _UPLOAD_DOC["components"]["schemas"]["Upload"]["properties"]
    assert {name for name, field in schema.items() if exporter.is_binary_schema(field)} == {"file", "spec"}
    yaml = pytest.importorskip("yaml")
    contract = yaml.safe_load((ROOT / "api" / "openapi.yaml").read_text(encoding="utf-8"))
    body = contract["paths"]["/v1/factory/attachments"]["post"]["requestBody"]
    upload = exporter._object_schema(contract, body["content"]["multipart/form-data"]["schema"])
    assert {name for name, field in upload["properties"].items()
            if exporter.is_binary_schema(exporter._resolve(contract, field))} == {"spec", "file", "image"}


def test_the_exporter_uses_the_engine_operation_ids():
    sys.path[:0] = [str(ROOT / "engine")]
    from boss_engine.services.api_operation_ids import stable_operation_id

    assert stable_operation_id("POST", "/v1/factory/attachments") == stable_operation_id(
        "post", "/v1/factory/attachments")
    text = (ROOT / "scripts" / "export_community_openapi.py").read_text(encoding="utf-8")
    assert "metatron_tui" not in text, "the exporter must not depend on the retired Python TUI"



def _exporter():
    spec = importlib.util.spec_from_file_location(
        "export_community_openapi", ROOT / "scripts" / "export_community_openapi.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_contract_check_reads_what_the_terminal_reads_not_the_bytes():
    """Another FastAPI renders a file field and a schema's titles differently: not a stale
    contract. A route, a parameter, a body field or a field's binary-ness that moved: stale."""
    import copy

    exporter = _exporter()
    newer = copy.deepcopy(_UPLOAD_DOC)
    newer["paths"]["/v1/factory/attachments"]["post"]["operationId"] = "x"
    pinned = copy.deepcopy(newer)
    exporter.canonical_binary(pinned)
    file_field = pinned["components"]["schemas"]["Upload"]["properties"]["file"]["anyOf"][0]["items"]
    assert file_field == {"type": "string", "format": "binary"}, "one canonical form"
    pinned["components"]["schemas"]["Upload"]["title"] = "Body_upload"   # a rendering detail
    assert exporter.differences(pinned, newer) == []
    gone = copy.deepcopy(pinned)
    del gone["paths"]["/v1/factory/attachments"]
    assert exporter.differences(gone, newer) == ["missing from the contract: POST /v1/factory/attachments"]
    as_text = copy.deepcopy(pinned)
    as_text["components"]["schemas"]["Upload"]["properties"]["spec"] = {"type": "string"}
    assert exporter.differences(as_text, newer) == ["changed: POST /v1/factory/attachments"]
    renamed = copy.deepcopy(pinned)
    props = renamed["components"]["schemas"]["Upload"]["properties"]
    props["drive_id"] = props.pop("drive_source_id")
    assert exporter.differences(renamed, newer) == ["changed: POST /v1/factory/attachments"]


def test_the_written_contract_has_one_binary_form_and_no_host_names():
    text = (ROOT / "api" / "openapi.yaml").read_text(encoding="utf-8")
    assert "contentMediaType: application/octet-stream" not in text
    assert "format: binary" in text
    assert "boss-1" not in text, "an internal host name copied from a docstring"


_CLEAN_DOC = {"paths": {"/v1/infra/storage/clean": {"post": {
    "operationId": "x",
    "parameters": [{"in": "query", "name": "limit", "required": False, "schema": {"type": "integer"}}],
    # an optional body: FastAPI writes it as anyOf [$ref, null]
    "requestBody": {"content": {"application/json": {"schema": {
        "anyOf": [{"$ref": "#/components/schemas/CleanBody"}, {"type": "null"}]}}}}}}},
    "components": {"schemas": {"CleanBody": {"type": "object", "required": ["project_id"],
                                              "properties": {"project_id": {"type": "string"},
                                                             "host_id": {"type": "string"}}}}}}


def test_the_contract_check_sees_drift_in_an_optional_body_required_flags_and_parameter_types():
    import copy

    exporter = _exporter()
    assert exporter.differences(copy.deepcopy(_CLEAN_DOC), _CLEAN_DOC) == []
    renamed = copy.deepcopy(_CLEAN_DOC)
    props = renamed["components"]["schemas"]["CleanBody"]["properties"]
    props["host"] = props.pop("host_id")
    assert exporter.differences(renamed, _CLEAN_DOC) == ["changed: POST /v1/infra/storage/clean"]
    unrequired = copy.deepcopy(_CLEAN_DOC)
    unrequired["components"]["schemas"]["CleanBody"]["required"] = []
    assert exporter.differences(unrequired, _CLEAN_DOC) == ["changed: POST /v1/infra/storage/clean"]
    retyped = copy.deepcopy(_CLEAN_DOC)
    retyped["paths"]["/v1/infra/storage/clean"]["post"]["parameters"][0]["schema"] = {"type": "string"}
    assert exporter.differences(retyped, _CLEAN_DOC) == ["changed: POST /v1/infra/storage/clean"]


def test_the_contract_check_sees_the_reviewers_two_drifts_in_the_written_contract():
    import copy

    yaml = pytest.importorskip("yaml")
    exporter = _exporter()
    contract = yaml.safe_load((ROOT / "api" / "openapi.yaml").read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]
    assert exporter.differences(copy.deepcopy(contract), contract) == []
    for name, change in (("CleanBody", lambda s: s["properties"].update(
                              {"host": s["properties"].pop("host_id")})),
                         ("A2AAcknowledgeRequest", lambda s: s.update({"required": []}))):
        assert name in schemas, name
        drifted = copy.deepcopy(contract)
        change(drifted["components"]["schemas"][name])
        assert exporter.differences(drifted, contract), f"{name} drift not seen"
