"""The caps BOSS wrote follow Docker's memory; the caps a person set stay (fix/memory-caps-follow-docker).

A student raised Docker Desktop's memory after the install and BOSS kept the old container caps:
every line the installer had appended to .env read as the operator's own. The helpers now record
the caps they write (.env.mem-auto beside .env, no secret in it). On every start, upgrade and
install, host_mem_limits.sh re-sizes a cap whose value is still the recorded one to the profile
for Docker's memory now, appends the new line (compose reads the last one; .env is never
rewritten) and says what changed. A cap edited by hand no longer matches the record and is kept.
Installs from before the record: a cap equal to what a profile writes is treated as BOSS's.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from boss_engine.services import host_sizing

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "scripts" / "install"
HOST = INSTALL / "host_mem_limits.sh"
WORKER = INSTALL / "worker_mem_limit.sh"
MIB = 1024 ** 2

FAKE_DOCKER = """#!/usr/bin/env bash
[[ " $* " == *MemTotal* && -n "${FAKE_MEM_BYTES:-}" ]] && { echo "$FAKE_MEM_BYTES"; exit 0; }
exit 1
"""
SECRETS = "BOSS_API_KEY=not-a-real-secret\nBOSS_GRAFANA_PORT=3002\n"


def _env(tmp_path: Path, mem_mb: int | None) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in {"docker": FAKE_DOCKER, "sudo": "#!/bin/sh\nexit 1\n"}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if not k.endswith("_MEM_LIMIT") and k not in ("BOSS_DOCKER_CMD", "COMPOSE_PROFILES")}
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    if mem_mb is not None:
        env["FAKE_MEM_BYTES"] = str(mem_mb * MIB)
    return env


def _start(tmp_path: Path, mem_mb: int | None) -> str:
    """What `boss up` / upgrade / install run: the worker's helper, then every other cap's."""
    env_file = tmp_path / ".env"
    said = ""
    for helper in (WORKER, HOST):
        done = subprocess.run(["bash", str(helper), str(env_file)], text=True,
                              capture_output=True, env=_env(tmp_path, mem_mb), timeout=60)
        assert done.returncode == 0, done.stderr
        assert done.stdout == ""
        said += done.stderr
    return said


def _last(env_file: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in env_file.read_text().splitlines():
        key, _, value = line.partition("=")
        out[key] = value
    return out


def _want(total_mb: int, kept: dict[str, str] | None = None) -> dict[str, str]:
    return dict(line.split("=", 1) for line in host_sizing.plan(total_mb, kept=kept).env_lines())


def _install(tmp_path: Path, text: str = SECRETS) -> Path:
    env_file = tmp_path / ".env"
    env_file.write_text(text)
    env_file.chmod(0o600)
    return env_file


def test_raising_dockers_memory_raises_the_caps_boss_wrote(tmp_path: Path) -> None:
    env_file = _install(tmp_path)
    _start(tmp_path, 8192)
    assert {k: v for k, v in _last(env_file).items() if k.endswith("_MEM_LIMIT")} == _want(8192)
    before = env_file.read_text()
    said = _start(tmp_path, 16384)                 # Docker Desktop raised to 16 GB
    got = _last(env_file)
    for key, value in _want(16384).items():
        assert got[key] == value, key
    assert env_file.read_text().startswith(before)   # appended, never rewritten
    assert "Docker now has 16.0 GB; raised " in said
    assert "BOSS_WORKER_MEM_LIMIT 768m -> 3072m" in said
    assert "set by hand" not in said
    # The record follows, so the next start at the same size changes nothing and says nothing.
    again_before = env_file.read_text()
    again = _start(tmp_path, 16384)
    assert env_file.read_text() == again_before and "Docker now has" not in again


def test_lowering_dockers_memory_lowers_them(tmp_path: Path) -> None:
    env_file = _install(tmp_path)
    _start(tmp_path, 16384)
    said = _start(tmp_path, 8192)
    got = _last(env_file)
    for key, value in _want(8192).items():
        assert got[key] == value, key
    assert "Docker now has 8.0 GB; lowered " in said


def test_a_cap_set_by_hand_is_kept_and_named(tmp_path: Path) -> None:
    env_file = _install(tmp_path)
    _start(tmp_path, 8192)
    with env_file.open("a") as fh:               # the operator edits one cap
        fh.write("BOSS_DB_MEM_LIMIT=3g\n")
    said = _start(tmp_path, 16384)
    got = _last(env_file)
    assert got["BOSS_DB_MEM_LIMIT"] == "3g"
    want = _want(16384, kept={"BOSS_DB_MEM_LIMIT": "3g"})
    for key, value in want.items():
        if key != "BOSS_DB_MEM_LIMIT":
            assert got[key] == value, key
    assert "Caps you set by hand are kept: BOSS_DB_MEM_LIMIT" in said
    assert "BOSS_DB_MEM_LIMIT 2048m" not in said


def test_an_exported_cap_is_the_operators_and_never_recorded(tmp_path: Path) -> None:
    env_file = _install(tmp_path)
    env = _env(tmp_path, 8192)
    env["BOSS_WEB_MEM_LIMIT"] = "1g"
    done = subprocess.run(["bash", str(HOST), str(env_file)], text=True, capture_output=True,
                          env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    assert _last(env_file)["BOSS_WEB_MEM_LIMIT"] == "1g"
    record = (tmp_path / ".env.mem-auto").read_text()
    assert "BOSS_WEB_MEM_LIMIT" not in record and "BOSS_DB_MEM_LIMIT=2048m" in record
    _start(tmp_path, 16384)
    assert _last(env_file)["BOSS_WEB_MEM_LIMIT"] == "1g"


def test_an_install_from_before_the_record_is_migrated(tmp_path: Path) -> None:
    """No .env.mem-auto: caps equal to what the 8 GB profile wrote are BOSS's; others are kept."""
    legacy = dict(_want(8192))
    legacy["BOSS_WEB_MEM_LIMIT"] = "700m"             # not a profile value: someone's own
    text = SECRETS + "".join(f"{k}={v}\n" for k, v in legacy.items())
    env_file = _install(tmp_path, text)
    said = _start(tmp_path, 16384)
    got = _last(env_file)
    # Beside a hand-set cap the API's share cannot be told from a hand-picked one: it is kept
    # (re-capping it could stop builds that run today); every profile cap follows Docker.
    want = _want(16384, kept={"BOSS_WEB_MEM_LIMIT": "700m",
                              "BOSS_API_MEM_LIMIT": legacy["BOSS_API_MEM_LIMIT"]})
    for key, value in want.items():
        assert got[key] == value, key
    assert got["BOSS_WEB_MEM_LIMIT"] == "700m"
    assert "raised " in said and "kept: BOSS_WEB_MEM_LIMIT, BOSS_API_MEM_LIMIT" in said
    record = _last(tmp_path / ".env.mem-auto")
    assert "BOSS_WEB_MEM_LIMIT" not in record and "BOSS_API_MEM_LIMIT" not in record
    assert record["BOSS_WORKER_MEM_LIMIT"] == "3072m"


def test_a_whole_legacy_set_moves_the_api_too(tmp_path: Path) -> None:
    text = SECRETS + "".join(f"{k}={v}\n" for k, v in _want(8192).items())
    env_file = _install(tmp_path, text)
    _start(tmp_path, 16384)
    assert {k: v for k, v in _last(env_file).items() if k.endswith("_MEM_LIMIT")} == _want(16384)


def test_a_legacy_install_at_the_same_size_is_only_recorded(tmp_path: Path) -> None:
    # Postgres's settings (perf/postgres-sizing) are BOSS's lines too: a whole legacy set.
    pg = dict(line.split("=", 1) for line in host_sizing.plan(8192).postgres_lines())
    text = SECRETS + "".join(f"{k}={v}\n" for k, v in {**_want(8192), **pg}.items())
    env_file = _install(tmp_path, text)
    said = _start(tmp_path, 8192)
    assert env_file.read_text() == text and "Docker now has" not in said
    assert _last(tmp_path / ".env.mem-auto") == {**_want(8192), **pg}


def test_the_old_35_percent_worker_is_kept_as_the_operators(tmp_path: Path) -> None:
    env_file = _install(tmp_path, SECRETS + "BOSS_WORKER_MEM_LIMIT=5734m\n")
    _start(tmp_path, 16384)
    _start(tmp_path, 32768)
    assert _last(env_file)["BOSS_WORKER_MEM_LIMIT"] == "5734m"


def test_an_unreadable_docker_changes_nothing(tmp_path: Path) -> None:
    env_file = _install(tmp_path)
    _start(tmp_path, 8192)
    before = env_file.read_text()
    said = _start(tmp_path, None)
    assert env_file.read_text() == before and "could not be read" in said


# ---- the plan's side (host_sizing.resize) ----------------------------------------------------

def test_resize_migrates_the_apis_share_only_when_a_plan_gave_it() -> None:
    legacy = _want(10240)
    out = {k: (new, kind) for k, new, _old, kind in
           host_sizing.resize(16384, auto={}, legacy=legacy, kept={})}
    assert out["BOSS_API_MEM_LIMIT"] == (_want(16384)["BOSS_API_MEM_LIMIT"], "resize")
    # An explicit 0 (no cap) and a hand-written form stay the operator's.
    for api in ("0", "4g"):
        mine = dict(legacy, BOSS_API_MEM_LIMIT=api)
        kinds = {k: kind for k, _n, _o, kind in
                 host_sizing.resize(16384, auto={}, legacy=mine, kept={})}
        assert kinds["BOSS_API_MEM_LIMIT"] == "kept", api


def test_resize_writes_a_missing_cap_and_never_touches_a_kept_one() -> None:
    out = host_sizing.resize(16384, auto={}, legacy={}, kept={"BOSS_DB_MEM_LIMIT": "3g"})
    kinds = {k: (new, kind) for k, new, _old, kind in out}
    assert kinds["BOSS_DB_MEM_LIMIT"] == ("3g", "new")
    # Beside a hand-set legacy cap, the API's legacy share is kept too.
    legacy = dict(_want(8192), BOSS_DB_MEM_LIMIT="3g")
    kinds = {k: kind for k, _n, _o, kind in
             host_sizing.resize(16384, auto={}, legacy=legacy, kept={})}
    assert kinds["BOSS_API_MEM_LIMIT"] == kinds["BOSS_DB_MEM_LIMIT"] == "kept"
    assert kinds["BOSS_WORKER_MEM_LIMIT"] == "resize"
    assert all(kind == "new" for _k, _n, _o, kind in out)


# ---- a reinstall carries the latest cap, not the first ---------------------------------------

def test_a_reinstall_keeps_the_resized_cap(tmp_path: Path) -> None:
    old = tmp_path / "old.env"
    old.write_text("BOSS_DB_MEM_LIMIT=2048m\nBOSS_API_KEY=x\nBOSS_DB_MEM_LIMIT=2560m\n")
    new = tmp_path / "new.env"
    new.write_text("BOSS_API_KEY=x\nBOSS_DB_MEM_LIMIT=\n")
    done = subprocess.run(["sh", str(INSTALL / "restore_preserved_env.sh"), str(old), str(new)],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert _last(new)["BOSS_DB_MEM_LIMIT"] == "2560m"


def test_install_re_derives_a_worker_cap_boss_wrote_and_says_the_change() -> None:
    text = (ROOT / "install.sh").read_text()
    block = text.split('boss_worker_mem_limit_in "$ENV_FILE"', 1)[1][:1600]
    assert "boss_mem_auto_value" in block and "boss_worker_mem_limit_derive" in block
    assert "boss_mem_auto_record" in block
    assert "grep -m 1 '^Memory caps: Docker now has'" in text     # the change is shown
