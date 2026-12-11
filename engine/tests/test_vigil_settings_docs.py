"""Every Vigil setting the console shows has its plain-words explanation (BOSSAPP-1678, S6).

The Settings screen renders `settings_docs.registry()` beside each knob and carries no text of its
own, so a knob without an entry here would be a knob without an explanation on screen.
"""
from __future__ import annotations

import json

from boss_engine.vigil import settings_docs, settings_store


def _leaves(value, prefix=""):
    for key, inner in value.items():
        path = f"{prefix}{key}"
        if isinstance(inner, dict):
            yield from _leaves(inner, path + ".")
        else:
            yield path


def test_every_org_knob_in_the_store_defaults_has_an_explanation():
    defaults = settings_store.defaults()
    missing = []
    for path in _leaves({k: v for k, v in defaults.items() if k not in ("detectors",
                                                                           "tier_overrides")}):
        if path not in settings_docs.KNOBS:
            missing.append(path)
    for tier in defaults["tier_overrides"].values():
        for field in tier:
            if f"tier_overrides.{field}" not in settings_docs.KNOBS:
                missing.append(f"tier_overrides.{field}")
    assert not missing, f"knobs with no explanation: {missing}"
    for path, knob in settings_docs.KNOBS.items():
        assert knob.get("label") and knob.get("doc"), path


def test_every_detector_parameter_the_store_holds_is_explained_by_s2():
    reg = settings_docs.registry()
    assert reg["detectors"], "S2's PARAMS registry is not reachable"
    missing = []
    for kind, cfg in settings_store.defaults()["detectors"].items():
        assert kind in reg["kinds"]
        for det, params in cfg["params"].items():
            assert reg["detectors"][det]["doc"], det
            for name in params:
                s2_name = settings_docs.PARAM_ALIASES.get(det, {}).get(name, name)
                if s2_name not in reg["detectors"][det]["params"]:
                    missing.append(f"{kind}.{det}.{name}")
    assert not missing, f"store parameters S2 does not document: {missing}"


def test_aliases_name_real_parameters_and_the_registry_is_plain_json():
    reg = settings_docs.registry()
    for det, names in settings_docs.PARAM_ALIASES.items():
        for s2_name in names.values():
            assert s2_name in reg["detectors"][det]["params"], (det, s2_name)
    assert set(reg["ensembles"]) == set(settings_store.ENSEMBLES)
    assert set(reg["knobs"]["false_positives.ensemble"]["options"]) == set(settings_store.ENSEMBLES)
    json.dumps(reg)
