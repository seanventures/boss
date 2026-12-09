"""A SAMPLE'S STAND-IN TARGET SAYS "sample" (wireframe G8, parity 2026-12-08): the Deployments
tab's environment carries `sample` only for a config-directory target on this machine whose folder
is the sample project's own stand-in folder; a host, another folder or another kind is not one."""
from __future__ import annotations

from boss_engine.services import standin_gateway
from boss_engine.services.project_experience.deployments import stand_in

DIR = "/srv/boss/samples/p1/production/config/tenants"


def _target(**over):
    t = {"id": "t1", "app_name": "Northgate", "environment": "production", "target_kind": "config_dir",
         "target_ref": f"local:{DIR}", "host_id": None,
         "required_resources": [{"kind": "config_dir", "directory": DIR, "transport": "local"}]}
    t.update(over)
    return t


def test_only_the_samples_own_folder_on_this_machine_is_a_stand_in(monkeypatch):
    seen = []

    def sample_dir(connection, settings, project_id, directory):
        seen.append((project_id, directory))
        return directory if directory == DIR else None

    monkeypatch.setattr(standin_gateway, "project_sample_dir", sample_dir)
    assert stand_in(None, "p1", _target()) is True
    assert seen == [("p1", DIR)]
    other = "/srv/partner/config"
    assert stand_in(None, "p1", _target(target_ref=f"local:{other}",
                                        required_resources=[{"kind": "config_dir", "directory": other}])) is False
    assert stand_in(None, "p1", _target(host_id="h1")) is False
    assert stand_in(None, "p1", _target(target_kind="compose")) is False


def test_a_read_that_fails_is_not_a_stand_in(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("no settings")

    monkeypatch.setattr(standin_gateway, "project_sample_dir", boom)
    assert stand_in(None, "p1", _target()) is False
