"""A WRITER OF THE SHARED DIRECTORY CANNOT START WORK IN THE BUILD RUNNER (Phase 0b-A).

The api and the build-runner share one directory of requests. The runner never builds a command
line from a request: the build host's argv is fixed (build_host.HOST_ARGV) and the job goes on
its stdin. And it starts nothing it cannot admit (build_host.admit_request): a well-formed name,
a known kind, an id and a lease of safe identifiers only, and an HMAC under a key derived from
the vault master key, which the shared directory never holds. Every other request (injected
arguments, path traversal, an unknown kind, a forged or missing signature, a field a request
never carries) is refused, logged and removed, and nothing is started.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import sys
import time
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ENGINE))

from boss_engine.services import build_host, build_runner  # noqa: E402

FAKE_HOST = """
import json, os, sys
sys.path.insert(0, {engine!r})
from boss_engine.services import build_host

job = build_host.read_job()
with open(os.path.join(os.environ["BOSS_BUILD_HOST_DIR"], "started.json"), "w") as fh:
    json.dump({{"argv": sys.argv[1:], "job": job._asdict()}}, fh)
raise SystemExit(build_host.child_main(job, lambda lease: {{"done": True}}, pass_lease=True))
"""

LEASE = {"job_id": "job_1", "fencing_token": "lease-1"}


@pytest.fixture
def runner_dir(tmp_path, monkeypatch):
    from boss_engine.identity import vault

    monkeypatch.setenv("BOSS_BUILD_HOST_DIR", str(tmp_path))
    monkeypatch.setenv("BOSS_BUILD_HOST", "runner")
    monkeypatch.delenv("BOSS_MASTER_KEY_FILE", raising=False)
    monkeypatch.setenv("BOSS_MASTER_KEY", base64.b64encode(b"m" * 32).decode())
    vault.reset_master_key_cache()
    fake = tmp_path / "fake_host.py"
    fake.write_text(FAKE_HOST.format(engine=str(ENGINE)))
    (tmp_path / "requests").mkdir(exist_ok=True)
    yield tmp_path, [sys.executable, str(fake)]
    vault.reset_master_key_cache()


def _write(base: Path, stem: str, request: dict) -> Path:
    path = base / "requests" / f"{stem}.json"
    path.write_text(json.dumps(request))
    return path


def _signed(kind: str, key: str, lease: dict) -> dict:
    job = build_host.job_for(kind, key, lease)
    return {"kind": kind, "key": key, "name": job.name, "lease": job.lease, "starts": 0,
            "at": time.time(), "sig": build_host.sign_request(job)}


def _forged_sig(request: dict) -> str:
    body = json.dumps({"v": 1, "kind": request["kind"], "key": request["key"],
                       "name": request["name"], "lease": request["lease"]},
                      sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(b"not the api's key", body, hashlib.sha256).hexdigest()


def _bad_requests() -> list[tuple[str, str, object]]:
    """(case, file stem, request or a builder of one)."""
    good = lambda: _signed("code.task", "crun_ok", LEASE)  # noqa: E731
    return [
        ("injected args in the id", "crun_ok",
         lambda: {**good(), "key": "crun_ok --exec=/bin/sh", "name": "crun_ok"}),
        ("a shell command in the id", "crun_ok",
         lambda: {**good(), "key": "crun_ok;touch /tmp/pwned"}),
        ("injected args in the lease", "crun_ok",
         lambda: {**good(), "lease": {"job_id": "job_1", "fencing_token": "$(touch /tmp/x)"}}),
        ("a field a lease never carries", "crun_ok",
         lambda: {**good(), "lease": {**LEASE, "argv": "--evil"}}),
        ("path traversal in the name", "crun_ok",
         lambda: {**good(), "name": "../../etc/cron.d/x"}),
        ("path traversal in the id", "crun_ok",
         lambda: {**good(), "key": "../../../etc/passwd"}),
        ("an unknown kind", "crun_ok",
         lambda: {**good(), "kind": "shell.exec"}),
        ("a name that is not its job's", "crun_other", good),
        ("a forged signature", "crun_ok",
         lambda: {**good(), "sig": _forged_sig(good())}),
        ("no signature", "crun_ok",
         lambda: {k: v for k, v in good().items() if k != "sig"}),
        ("a signature for another lease", "crun_ok",
         lambda: {**good(), "lease": {"job_id": "job_2", "fencing_token": "lease-9"}}),
        ("not an object", "crun_ok", lambda: ["code.task", "crun_ok"]),
    ]


@pytest.mark.parametrize("case,stem,make", _bad_requests(), ids=[c[0] for c in _bad_requests()])
def test_a_malicious_request_is_refused_logged_and_removed(runner_dir, caplog, case, stem, make):
    base, argv = runner_dir
    path = _write(base, stem, make())
    runner = build_runner.Runner(argv=argv, tick=0.05)
    with caplog.at_level(logging.WARNING, logger="boss.build_runner"):
        runner.step()
    assert runner.children == {}, f"{case}: a build host was started"
    assert not (base / "started.json").exists(), case
    assert not path.exists(), f"{case}: the refused request was left in place"
    assert not build_host.paths(stem)["result"].exists(), "a refusal answers nothing"
    refused = [r for r in caplog.records if "build_request_refused" in r.getMessage()]
    assert refused, f"{case}: the refusal was not logged"


def test_a_request_file_that_is_a_link_is_refused(runner_dir, caplog):
    base, argv = runner_dir
    target = base / "elsewhere.json"
    target.write_text(json.dumps(_signed("code.task", "crun_ok", LEASE)))
    link = base / "requests" / "crun_ok.json"
    os.symlink(target, link)
    runner = build_runner.Runner(argv=argv, tick=0.05)
    with caplog.at_level(logging.WARNING, logger="boss.build_runner"):
        runner.step()
    assert runner.children == {} and not link.exists() and target.exists()
    assert any("build_request_refused" in r.getMessage() for r in caplog.records)


def test_a_badly_named_request_file_is_refused(runner_dir, caplog):
    base, argv = runner_dir
    path = _write(base, "crun ok;id", _signed("code.task", "crun_ok", LEASE))
    runner = build_runner.Runner(argv=argv, tick=0.05)
    with caplog.at_level(logging.WARNING, logger="boss.build_runner"):
        runner.step()
    assert runner.children == {} and not path.exists()
    assert any("build_request_refused" in r.getMessage() for r in caplog.records)


def test_a_refusal_log_line_is_one_line(runner_dir, caplog):
    base, argv = runner_dir
    path = _write(base, "crun_ok", {**_signed("code.task", "crun_ok", LEASE),
                                    "kind": "x\nFORGED LOG LINE"})
    runner = build_runner.Runner(argv=argv, tick=0.05)
    with caplog.at_level(logging.WARNING, logger="boss.build_runner"):
        runner.step()
    assert not path.exists()
    for record in caplog.records:
        assert "\n" not in record.getMessage() and "\r" not in record.getMessage()


def test_a_signed_request_starts_the_fixed_command_line_with_the_job_on_stdin(runner_dir):
    base, argv = runner_dir
    _write(base, "selffix__sfx_1", _signed("self_fix.build", "sfx_1",
                                           {"job_id": "job_s", "worker_id": "w-1",
                                            "lease_token": "tok"}))
    runner = build_runner.Runner(argv=argv, tick=0.05)
    runner.step()
    assert list(runner.children) == ["selffix__sfx_1"]
    runner.children["selffix__sfx_1"].wait(timeout=30)
    started = json.loads((base / "started.json").read_text())
    assert started["argv"] == [], "the build host's command line carries nothing of the request"
    assert started["job"] == {"kind": "self_fix.build", "key": "sfx_1", "name": "selffix__sfx_1",
                              "lease": {"job_id": "job_s", "lease_token": "tok",
                                        "worker_id": "w-1"}}
    runner.step()
    assert json.loads(build_host.paths("selffix__sfx_1")["result"].read_text()) == {"done": True}


def test_the_api_signs_what_it_writes_and_the_runner_admits_it(runner_dir):
    base, _argv = runner_dir
    job = build_host.job_for("investigation.run", "inv_1", {**LEASE, "note": "dropped"})
    assert "note" not in job.lease, "a request carries identifiers only"
    assert build_host._submit_to_runner(job, build_host.sign_request(job), None,
                                        only_join=False) == "submitted"
    admitted, request = build_host.admit_request(build_host.paths(job.name)["request"])
    assert admitted == job and request["sig"]


def test_the_build_host_argv_is_fixed_and_never_names_the_job():
    assert build_host.HOST_ARGV == (sys.executable, "-m", "apps.api.build_host")
    source = (ENGINE / "boss_engine/services/build_host.py").read_text()
    spawn = source[source.index("def spawn("):source.index("# ── the API side")]
    assert "shell=False" in spawn and "HOST_ARGV" in spawn


@pytest.mark.parametrize("told", [
    "", "not json", json.dumps(["code.task"]),
    json.dumps({"kind": "code.task", "key": "crun_1 --x", "lease": {}}),
    json.dumps({"kind": "rm", "key": "crun_1", "lease": {}}),
    json.dumps({"kind": "code.task", "key": "crun_1", "lease": {"job_id": "a b"}}),
    json.dumps({"kind": "code.task", "key": "crun_1", "lease": {"cmd": "x"}}),
])
def test_a_build_host_refuses_a_job_it_cannot_trust(told):
    with pytest.raises(build_host.BadHostedJob):
        build_host.read_job(io.StringIO(told))


def test_the_api_refuses_an_id_that_is_not_an_identifier(monkeypatch, tmp_path):
    monkeypatch.setenv("BOSS_BUILD_HOST_DIR", str(tmp_path))
    monkeypatch.setenv("BOSS_BUILD_HOST", "detached")
    with pytest.raises(build_host.BadHostedJob):
        build_host.run_hosted("code.task", "crun_1\nFORGED", LEASE)
    with pytest.raises(build_host.BadHostedJob):
        build_host.run_hosted("code.task", "crun_1", {"job_id": "j", "fencing_token": "a;b"})
