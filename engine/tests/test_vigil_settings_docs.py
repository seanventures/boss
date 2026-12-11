"""Every Vigil setting the console shows has its plain-words explanation (BOSSAPP-1678, S6).

The Settings screen renders `settings_docs.registry()` beside each knob and carries no text of its
own, so a knob without an entry here would be a knob without an explanation on screen. The store
holds `VigilSettings.to_dict()`; detector parameters are explained by S2's PARAMS, everything else
by settings_docs.KNOBS.
"""
from __future__ import annotations

import json

from boss_engine.vigil import settings as vs
from boss_engine.vigil import settings_docs, settings_store


def _leaves(value, prefix=""):
    for key, inner in value.items():
        path = f"{prefix}{key}"
        if isinstance(inner, dict):
            yield from _leaves(inner, path + ".")
        else:
            yield path


def test_every_org_knob_in_the_stored_shape_has_an_explanation():
    defaults = settings_store.defaults()
    missing = []
    flat = {k: v for k, v in defaults.items() if k not in ("detectors", "tiers")}
    for path in _leaves(flat):
        if path not in settings_docs.KNOBS:
            missing.append(path)
    for tier in defaults["tiers"].values():
        for field in tier:
            if f"tiers.{field}" not in settings_docs.KNOBS:
                missing.append(f"tiers.{field}")
    assert not missing, f"knobs with no explanation: {missing}"
    for path, knob in settings_docs.KNOBS.items():
        assert knob.get("label") and knob.get("doc"), path


def test_every_detector_parameter_the_store_holds_is_explained_by_s2():
    reg = settings_docs.registry()
    missing = []
    for kind, dets in settings_store.defaults()["detectors"].items():
        assert kind in reg["kinds"], kind
        for det, cfg in dets.items():
            assert reg["detectors"][det]["doc"], det
            for name in cfg["params"]:
                if name not in reg["detectors"][det]["params"]:
                    missing.append(f"{kind}.{det}.{name}")
    assert not missing, f"store parameters S2 does not document: {missing}"


def test_the_registry_is_plain_json_and_names_the_real_ensembles():
    reg = settings_docs.registry()
    assert set(reg["ensembles"]) == set(vs.ENSEMBLE_RULES)
    assert set(reg["knobs"]["ensemble"]["options"]) == set(vs.ENSEMBLE_RULES)
    json.dumps(reg)
