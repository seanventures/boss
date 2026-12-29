"""Leftovers on a small host are found and removed, and nothing live is touched (Phase 0b-B).

Read on the laptop install (2026-12-28): reviewers' copies and e-mail reviews in /tmp under
prefixes the reaper did not know, preview logs of long-ended previews, 44 build-database ledger
rows open for weeks after build-services (tmpfs) was recreated, and Docker's build cache only
bounded on a dedicated host past 75% disk. leftover_cleaner runs hourly from the reaper, with a
dry run and metrics; build_services' reconciler now closes the legacy-prefix and owner-less rows.
Disk pressure joins memory pressure in GET /v1/system/resources.
"""
from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from boss_engine.services import build_services as bs
from boss_engine.services import leftover_cleaner as lc
from boss_engine.services import memory_pressure, owned_process, resource_ledger, self_telemetry

DAY = 24 * 3600


def _old(path: Path, seconds: float) -> None:
    stamp = time.time() - seconds
    for root, dirs, files in os.walk(path):
        for name in [*dirs, *files]:
            os.utime(os.path.join(root, name), (stamp, stamp))
    os.utime(path, (stamp, stamp))


def _tree(tmp: Path, name: str, age: float) -> Path:
    d = tmp / name
    (d / "repo").mkdir(parents=True)
    (d / "repo" / "file.txt").write_text("x" * 1000)
    _old(d, age)
    return d


# ---- temp trees -----------------------------------------------------------------------------

def test_an_old_unclaimed_review_copy_goes_and_every_live_one_stays(tmp_path: Path) -> None:
    gone = _tree(tmp_path, "boss-review-copy-abc", DAY)
    mail = _tree(tmp_path, "boss-email-review.XyZ", DAY)
    young = _tree(tmp_path, "boss-review-copy-new", 60)
    claimed = _tree(tmp_path, "boss-review-copy-claimed", DAY)
    worked_in = _tree(tmp_path, "boss-baseline-cwd", DAY)
    other = _tree(tmp_path, "not-boss-review-copy", DAY)
    (young / "repo" / "file.txt").touch()
    kw: dict[str, Any] = dict(tmp=tmp_path, claimed={str(claimed / "repo")},
                              cwds={str(worked_in / "repo")})
    dry = lc.temp_dirs(dry_run=True, **kw)
    assert sorted(dry["paths"]) == sorted([str(gone), str(mail)])
    assert dry["bytes"] >= 2000 and gone.exists() and mail.exists()       # a dry run removes nothing
    real = lc.temp_dirs(dry_run=False, **kw)
    assert real["items"] == 2 and not gone.exists() and not mail.exists()
    for kept in (young, claimed, worked_in, other):
        assert kept.exists(), kept


def test_a_tree_written_recently_deep_inside_stays(tmp_path: Path) -> None:
    d = _tree(tmp_path, "boss-review-copy-busy", DAY)
    (d / "repo" / "file.txt").write_text("still being read")     # newest mtime two levels down
    assert lc.temp_dirs(dry_run=False, tmp=tmp_path, claimed=set(), cwds=set())["items"] == 0
    assert d.exists()


# ---- preview logs ---------------------------------------------------------------------------

def test_preview_logs_of_ended_previews_go_after_a_day(tmp_path: Path) -> None:
    (tmp_path / "_logs").mkdir()
    old_ended = tmp_path / "prev_aaaaaaaaaaaaaaaaaaaa.log"
    old_live = tmp_path / "prev_bbbbbbbbbbbbbbbbbbbb.log"
    recent = tmp_path / "_logs" / "prev_cccccccccccccccccccc.log"
    old_in_logs = tmp_path / "_logs" / "prev_dddddddddddddddddddd.log"
    not_a_preview = tmp_path / "notes.log"
    for f in (old_ended, old_live, recent, old_in_logs, not_a_preview):
        f.write_text("log")
    for f in (old_ended, old_live, old_in_logs, not_a_preview):
        os.utime(f, (time.time() - 2 * DAY,) * 2)
    live = {"prev_bbbbbbbbbbbbbbbbbbbb"}
    dry = lc.preview_logs(dry_run=True, live_ids=live, root=tmp_path)
    assert sorted(dry["paths"]) == sorted([str(old_ended), str(old_in_logs)])
    assert old_ended.exists()
    lc.preview_logs(dry_run=False, live_ids=live, root=tmp_path)
    assert not old_ended.exists() and not old_in_logs.exists()
    assert old_live.exists() and recent.exists() and not_a_preview.exists()
    # Liveness unknown (the database did not answer): every log stays.
    old_live.unlink()
    os.utime(recent, (time.time() - 2 * DAY,) * 2)
    assert lc.preview_logs(dry_run=False, live_ids={"*"}, root=tmp_path)["items"] == 0


# ---- docker ---------------------------------------------------------------------------------

class FakeDocker:
    def __init__(self, df: str = "", volumes: str = "") -> None:
        self.df, self.vols, self.calls = df, volumes, []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[:2] == ["system", "df"]:
            return self.df
        if args[:2] == ["volume", "ls"]:
            return self.vols
        return ""


def test_only_dangling_volumes_with_this_installs_label_are_removed() -> None:
    docker = FakeDocker(volumes="a1\nb2\n")
    dry = lc.volumes(dry_run=True, install_id="inst_1", docker=docker)
    ls = docker.calls[0]
    assert "dangling=true" in ls and "label=boss.install_id=inst_1" in ls
    assert dry["items"] == 2 and not any(c[:2] == ["volume", "rm"] for c in docker.calls)
    lc.volumes(dry_run=False, install_id="inst_1", docker=docker)
    assert [c for c in docker.calls if c[:2] == ["volume", "rm"]] == [
        ["volume", "rm", "a1"], ["volume", "rm", "b2"]]
    assert lc.volumes(dry_run=False, install_id=None, docker=FakeDocker("", "x"))["items"] == 0


@pytest.mark.parametrize("dedicated, pruned", [(True, True), (False, False)])
def test_the_build_cache_is_pruned_only_above_its_cap_and_on_a_host_boss_owns(
        dedicated: bool, pruned: bool) -> None:
    below = FakeDocker(df="Images\t3GB\nBuild Cache\t4.2GB\n")
    assert lc.build_cache(dry_run=False, docker=below, cap_gb=10, dedicated=True)["items"] == 0
    assert not any(c[0] == "builder" for c in below.calls)
    above = FakeDocker(df="Images\t3GB\nBuild Cache\t31.5GB\n")
    got = lc.build_cache(dry_run=False, docker=above, cap_gb=10, dedicated=dedicated,
                         cap_flag="--max-used-space")
    prune = [c for c in above.calls if c[0] == "builder"]
    assert bool(prune) == pruned
    assert got["over_by_bytes"] == int(31.5e9) - int(10e9)
    if pruned:
        assert "until=72h" in prune[0] and "10gb" in prune[0]
    else:
        assert "BOSS_BUILD_CACHE_PRUNE" in got["skipped"]
    dry = FakeDocker(df="Build Cache\t31.5GB\n")
    assert lc.build_cache(dry_run=True, docker=dry, cap_gb=10, dedicated=True)["items"] == 1
    assert not any(c[0] == "builder" for c in dry.calls)
    assert lc.build_cache(dry_run=False, docker=FakeDocker(df="Build Cache\t99GB\n"),
                          cap_gb=0, dedicated=True)["items"] == 0      # 0: no cap


# ---- worktree records ----------------------------------------------------------------------

def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"})


def _run_git(args: list[str]) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True)
    return done.stdout + done.stderr if done.returncode == 0 else ""


def test_records_of_vanished_worktrees_are_pruned_and_a_live_or_locked_one_stays(
        tmp_path: Path) -> None:
    cache = tmp_path / "repos"
    repo = cache / "app"
    repo.mkdir(parents=True)
    _git("init", "-q", cwd=repo)
    _git("commit", "-q", "--allow-empty", "-m", "init", cwd=repo)
    for name in ("gone", "live", "locked"):
        _git("worktree", "add", "-q", "--detach", str(tmp_path / name), cwd=repo)
    _git("worktree", "lock", str(tmp_path / "locked"), cwd=repo)
    for name in ("gone", "locked"):
        subprocess.run(["rm", "-rf", str(tmp_path / name)], check=True)
    for meta in (repo / ".git" / "worktrees").iterdir():
        _old(meta, 2 * DAY)
    roots = lc.repo_roots(cache)
    assert roots == [repo]
    dry = lc.worktrees(dry_run=True, roots=roots, git=_run_git)
    assert dry["items"] == 1 and "gone" in dry["records"][0]
    assert sorted(p.name for p in (repo / ".git" / "worktrees").iterdir()) == [
        "gone", "live", "locked"]
    lc.worktrees(dry_run=False, roots=roots, git=_run_git)
    assert sorted(p.name for p in (repo / ".git" / "worktrees").iterdir()) == ["live", "locked"]
    assert (tmp_path / "live").exists()


# ---- the pass -------------------------------------------------------------------------------

def test_a_pass_reports_every_category_and_counts_metrics(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lc.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(lc, "repo_roots", lambda base=None: [])
    _tree(tmp_path, "boss-review-copy-old", DAY)
    metrics = self_telemetry.Metrics()
    monkeypatch.setitem(self_telemetry._STATE, "metrics", metrics)
    monkeypatch.setenv(lc.DRY_RUN_ENV, "1")
    got = lc.run(None, docker=FakeDocker(df="Build Cache\t1GB\n"), git=_run_git)
    assert got["dry_run"] is True and (tmp_path / "boss-review-copy-old").exists()
    assert set(lc.CATEGORIES) <= set(got) and got["totals"]["items"] >= 1
    assert got["preview_logs"]["items"] == 0          # no database: liveness unknown, kept
    rendered = metrics.render()
    assert 'boss_cleanup_items_total{category="temp_dirs",mode="dry_run"} 1' in rendered
    assert "boss_cleanup_bytes_total" in rendered
    assert lc.last_report()["totals"] == got["totals"]
    monkeypatch.delenv(lc.DRY_RUN_ENV)
    lc.run(None, dry_run=False, docker=FakeDocker(), git=_run_git)
    assert not (tmp_path / "boss-review-copy-old").exists()


def test_the_reaper_runs_the_cleaner() -> None:
    text = (Path(lc.__file__).parent / "resource_reaper.py").read_text()
    assert "leftover_cleaner.tick(engine)" in text


# ---- the build-database ledger ------------------------------------------------------------

class FakeLedger(resource_ledger.DbLedger):
    def __init__(self, rows: list[dict[str, Any]]) -> None:   # noqa: D401 — no engine
        self.rows, self.released = rows, []

    def open_resources(self, kind, prefix, *, limit=100, after=None):
        return [r for r in self.rows if r["handle"].startswith(prefix)
                and r["id"] not in self.released][:limit]

    def release_owned_row(self, row_id, kind, handle, reason):
        self.released.append(row_id)
        return 1


class AbsentConn:
    def execute(self, sql, params=None):
        class R:
            def fetchone(self):
                return (False, False)
        return R()


def _row(i: int, prefix: str, owner_kind: str, age_hours: float) -> dict[str, Any]:
    name = f"{prefix}{i:016x}"
    return {"id": f"own_{i}", "handle": f"pg:build-services:5433/{name}",
            "owner_kind": owner_kind, "owner_id": "api" if owner_kind == "api" else f"crun_{i}",
            "owner_chain": [], "created_at": datetime.now(timezone.utc) - timedelta(hours=age_hours),
            "meta": {"database": name, "service": "postgres", "install": "inst"}}


def test_legacy_prefix_and_owner_less_rows_are_closed_once_their_database_is_gone(
        monkeypatch) -> None:
    srv = bs._Server(host="build-services", port=5433, user="postgres", password="x",
                     dbname="postgres")
    rows = [_row(1, "boss_run_", "api", 24 * 40),          # legacy prefix, no run owner, weeks old
            _row(2, "boss_run_", "code_run", 24 * 30),     # legacy prefix, a blocked run's
            _row(3, "boss_test_run_", "api", 24),          # current prefix, no run owner
            _row(4, "boss_test_run_", "api", 1),           # owner-less and young: held
            _row(5, "boss_run_", "code_run", 24)]          # its run is live: held
    ledger = FakeLedger(rows)
    monkeypatch.setattr(owned_process, "_LEDGER", ledger)
    monkeypatch.setattr(bs, "_LEDGER_SCAN_CURSORS", {})
    got: dict[str, list[str]] = {}
    for pre in ("boss_test_run_", "boss_run_"):
        out = bs._reconcile_absent_ledger_entries(
            AbsentConn(), srv, live={"crun_5"}, mine=set(), install="inst", pre=pre,
            min_age=300, skip=set())
        got[pre] = out.get("reconciled", [])
    assert sorted(ledger.released) == ["own_1", "own_2", "own_3"]
    assert got["boss_run_"] and got["boss_test_run_"]
    assert bs.UNOWNED_STALE_SECONDS >= 6 * 3600


def test_reap_reconciles_every_prefix_it_scans() -> None:
    text = Path(bs.__file__).read_text()
    body = text.split("def reap(", 1)[1].split("\ndef ", 1)[0]
    assert "for scan in scan_prefixes" in body and "pre=scan" in body


# ---- disk pressure --------------------------------------------------------------------------

@pytest.mark.parametrize("used, free, level", [(0.5, 200.0, "ok"), (0.87, 60.0, "elevated"),
                                               (0.5, 8.0, "elevated"), (0.96, 40.0, "critical"),
                                               (0.6, 2.0, "critical")])
def test_disk_pressure_has_levels(used: float, free: float, level: str) -> None:
    got = memory_pressure.disk_verdict([{"path": "/", "used_fraction": used, "free_gb": free}])
    assert got["level"] == level
    assert bool(got["reasons"]) == (level != "ok")


def test_the_resources_report_carries_disk_beside_memory(monkeypatch) -> None:
    monkeypatch.setattr(memory_pressure, "disk", lambda paths=(): [
        {"path": "/", "total_gb": 100.0, "free_gb": 2.0, "used_fraction": 0.98}])
    got = memory_pressure.report(None)
    assert got["disk"]["level"] == "critical" and got["level"] == "critical"
    assert any("disk under /" in r for r in got["reasons"])
    assert got["memory_level"] in ("ok", "elevated", "critical")
    real = memory_pressure.disk(("/", "/"))
    assert len(real) == 1 and 0 <= real[0]["used_fraction"] <= 1
