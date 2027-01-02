"""A boss.deploy.yaml a build writes is judged by the deploy's own validator before the PR merges.

A Python web app's build wrote `metrics: {path: /metrics}` and `health: /` as its whole
boss.deploy.yaml; every gate passed, the PR merged, and Infra › Deploy refused it with "version
must be 1 (found None)". The observability standard said to ADD `metrics:` to the manifest and
nothing in the build read the file the way the deploy does."""
from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

from boss_engine.services import (deploy_manifest_gate as gate, governed_code_task_service as gcts,
                                  lineage_cap, platform_standards, quality_bar)
from boss_engine.services.app_deploy_manifest import ManifestError, load_manifest
from boss_engine.services.factory_view import GATE_LABELS, GATE_NOUNS
from boss_engine.services.plain_words import FAILED_WORDS

REPORTED = "metrics: {path: /metrics}\nhealth: /\n"
REPORTED_SECOND = "health: /health\nmetrics: {path: /metrics}\n"
VALID = ("version: 1\nname: notes\nkind: commands\ninstall: [\"./run.sh\"]\n"
         "health: [{url: \"{target.public_url}/health\", expect: 200}]\n"
         "metrics: {path: /metrics}\n")


def _tree(tmp_path: Path, files: dict) -> Path:
    for rel, text in files.items():
        fp = tmp_path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("text", [REPORTED, REPORTED_SECOND])
def test_the_reported_manifest_fails_the_build_with_the_deploys_own_words(tmp_path, text):
    with pytest.raises(ManifestError, match="version must be 1"):
        load_manifest(text)  # what Infra › Deploy says about it
    root = _tree(tmp_path, {"notes/boss.deploy.yaml": text, "notes/app.py": "print(1)\n"})
    rec = gate.check(root, ["notes/app.py", "notes/boss.deploy.yaml"])
    assert rec["ok"] is False and rec["checked"] == ["notes/boss.deploy.yaml"]
    assert "version must be 1 (found None)" in rec["words"]
    brief = gate.repair_brief(rec)
    assert "notes/boss.deploy.yaml" in brief and "version must be 1" in brief
    assert "WHOLE manifest" in brief and gate.MINIMAL_MANIFEST in brief


def test_a_valid_manifest_passes_and_one_outside_the_change_is_not_judged(tmp_path):
    root = _tree(tmp_path, {"notes/boss.deploy.yaml": VALID,
                            "other/boss.deploy.yaml": REPORTED})
    rec = gate.check(root, ["./notes/boss.deploy.yaml", "notes/app.py"])
    assert rec == {"ok": True, "checked": ["notes/boss.deploy.yaml"], "invalid": [], "words": ""}
    assert gate.repair_brief(rec) == ""


def test_no_manifest_in_the_change_and_a_deleted_one_are_not_judged(tmp_path):
    assert gate.check(tmp_path, ["app.py"])["checked"] == []
    assert gate.check(tmp_path, ["gone/boss.deploy.yaml"])["checked"] == []
    assert gate.manifests_changed(["../x/boss.deploy.yaml", "a/boss.deploy.yaml",
                                   "a/boss.deploy.yaml"]) == ["a/boss.deploy.yaml"]


def _filled(text: str) -> str:
    return re.sub(r"<[^>]*>", "app", text).replace("[app]", "[\"./run.sh\"]")


def test_the_manifest_the_fix_round_is_shown_is_one_the_deploy_accepts():
    assert load_manifest(_filled(gate.MINIMAL_MANIFEST)).version == 1


def test_the_observability_standard_shows_a_whole_valid_manifest():
    text = platform_standards.OBSERVABILITY_STANDARD
    assert "WHOLE manifest" in text and gate.GATE in text
    block = text.split("the smallest valid one is:\n\n", 1)[1].split("\n\n", 1)[0]
    example = "\n".join(line[4:] for line in block.splitlines())
    assert example.startswith("version: 1")
    manifest = load_manifest(_filled(example))
    assert manifest.metrics and manifest.health
    assert "whole version-1 manifest" in platform_standards.METRICS_TEST_REQUIREMENT


def test_the_gate_blocks_at_every_bar_and_is_named_everywhere():
    for bar in quality_bar.PRESETS:
        assert quality_bar.gate_blocks(gate.GATE, bar)
    assert gate.GATE in GATE_LABELS and gate.GATE in GATE_NOUNS and gate.GATE in FAILED_WORDS
    assert gate.GATE in gcts._CONVERGEABLE, "the fix round gets the manifest errors as its brief"
    assert gate.GATE in gcts._ALL_GATE_NAMES and gate.GATE in gcts._ADVISORY_HARD_FLOOR
    assert gate.GATE in lineage_cap._CAUSE_ORDER
    web = (Path(__file__).resolve().parents[2] / "apps/web/lib/plain-words.ts").read_text()
    assert web.count(f"{gate.GATE}:") == 2


def test_the_pipeline_judges_it_every_round_and_says_it_on_the_draft_pr():
    src = inspect.getsource(gcts)
    assert src.count("_judge_deploy_manifest()") >= 2, "judged at first and after each fix round"
    assert "_details[_deploy_manifest_gate.GATE]" in src
    assert "finding_bits.append(_deploy_manifest_gate.repair_brief(_manifest_record))" in src
    assert "_deploy_manifest_gate.repair_brief(_manifest_record)" in src.split(
        "_repair_note = (")[1][:4000], "the repair round's note names the manifest errors"


def test_the_deploy_refusal_names_the_whole_fix_in_one_line():
    with pytest.raises(ManifestError) as exc:
        load_manifest(REPORTED)
    line = gate.fix_line("idea-wall/boss.deploy.yaml", exc.value)
    assert "\n" not in line and "version: 1" in line and "`name`" in line and "install" in line
    assert "idea-wall/boss.deploy.yaml" in line
    other = gate.fix_line("x/boss.deploy.yaml", "kind must be 'commands' or 'compose'")
    assert "kind must be" in other and "deploy again" in other
    src = inspect.getsource(__import__("boss_engine.services.stack_deploy",
                                       fromlist=["x"]))
    assert "fix_line(path, exc)" in src, "Infra › Deploy's refusal carries the one-line fix"


_REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("rel", ["boss.deploy.yaml",
                                 *sorted(str(p.relative_to(_REPO))
                                         for p in (_REPO / "templates").rglob("boss.deploy.yaml")),
                                 *sorted(str(p.relative_to(_REPO))
                                         for p in (_REPO / "packs").rglob("boss.deploy.yaml"))])
def test_every_manifest_boss_ships_is_one_its_own_deploy_accepts(rel):
    """What BOSS itself ships (its own manifest, template samples, packs) passes the same
    validator an agent-written one is judged by."""
    assert gate.check(_REPO, [rel]) == {"ok": True, "checked": [rel], "invalid": [], "words": ""}
