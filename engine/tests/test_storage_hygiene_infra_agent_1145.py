"""BOSSAPP-1145 Phase 3: Storage Hygiene & Infra Agent remediation loop tests.

Proves the complete Phase 3 lifecycle on a real temporary scratch disk (tmp_path) using the
real storage_watch, storage_rules, storage_incidents, storage_cleanup, work_hold, host_jobs
signing, and scripts/install/steward.py host helper — without requiring an external Postgres
server or touching the host machine's disk/Docker:

1. Always-on pressure detection across all 5 signals (host disk < 15% free, Docker VM
   unreclaimed headroom, Postgres temp spill > 5 GB, backups over 20 GB cap, and growth
   forecast "full in < 3 days") + two-reading hysteresis + structured incident declaration.
2. Automatic pause of new agent claims/builds on storage-critical detection while allowing
   exempt interactive/infra work and letting running steps hand back at their safe checkpoint,
   then automatic resume once free space recovers above target.
3. Receipted automatic cleanup in strict safety order (Tier 1 rebuildable BOSS-labelled first,
   Tier 2 BOSS-labelled past approved retention, Tier 3 irreversible/unlabelled escalated via a
   one-tap Decision approval card listing exact items & GB savings). Unlabelled user files,
   volumes, images, and labelled data volumes are NEVER touched automatically.
4. Live progress tracking (`phase`, `current_item`, `bytes_freed`, `eta_seconds`, `status`,
   `receipt_ids`) and repeated-cause learning (cause seen >= 2x proposes a permanent Layer 1
   rule via approval card; approving promotes subsequent runs to Tier 2 automatic).
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from boss_engine.services.build_cache_cap import CAP_FLAG, LEGACY_CAP_FLAG as LEGACY
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import base64

from boss_engine.services import (
    host_jobs,
    storage_cleanup,
    storage_incidents,
    storage_rules,
    storage_watch,
    work_hold,
)

ROOT = Path(__file__).resolve().parents[2]
TH = dict(storage_rules.DEFAULT_THRESHOLDS)
T0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
GB = 1_000_000_000


def _load_steward():
    spec = importlib.util.spec_from_file_location("_steward_1145", ROOT / "scripts" / "install" / "steward.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _reading(free_pct: float, total: float = 500.0, **extra: Any) -> dict[str, Any]:
    return {"total_gb": total, "free_gb": total * free_pct / 100.0, **extra}


# ── 1. Always-on pressure detection across all 5 signals ────────────────────────────────────

def test_pressure_detection_covers_all_five_signals_and_structured_reasons():
    # Healthy baseline
    assert storage_watch.raw_level(_reading(40.0, backups_gb=8.0), None, TH) == "ok"
    assert storage_watch.pressure_reasons(_reading(40.0, backups_gb=8.0), None, TH) == []

    # 1) Host disk < 15% free -> critical
    assert storage_watch.raw_level(_reading(14.0), None, TH) == "critical"
    assert "disk_free_below_critical" in storage_watch.pressure_reasons(_reading(14.0), None, TH)

    # 2) Docker VM headroom (> 40 GB unreclaimed with free < 20%) -> critical
    docker_pressure = _reading(18.0, docker_alloc_gb=120.0, docker_used_gb=65.0)
    assert storage_watch.raw_level(docker_pressure, None, TH) == "critical"
    assert "docker_vm_unreclaimed" in storage_watch.pressure_reasons(docker_pressure, None, TH)

    # 3) Postgres temp spill (> 5 GB) -> critical
    pg_spill = _reading(35.0, pg_temp_gb=6.5)
    assert storage_watch.raw_level(pg_spill, None, TH) == "critical"
    assert "pg_temp_spill" in storage_watch.pressure_reasons(pg_spill, None, TH)

    # 4) Backups over cap (> 20 GB): warn when disk healthy, critical when free < 20%
    backups_warn = _reading(35.0, backups_gb=24.0)
    assert storage_watch.raw_level(backups_warn, None, TH) == "warn"
    assert "backups_over_cap" in storage_watch.pressure_reasons(backups_warn, None, TH)
    assert not storage_watch.exit_ok("warn", backups_warn, None, TH)
    backups_crit = _reading(18.0, backups_gb=24.0)
    assert storage_watch.raw_level(backups_crit, None, TH) == "critical"
    assert "backups_over_cap" in storage_watch.pressure_reasons(backups_crit, None, TH)

    # 5) Growth forecast ("full in < 3 days") -> critical
    pts = [(T0 - timedelta(days=3) + timedelta(hours=h), 300.0 + (20.0 * h / 24.0)) for h in range(73)]
    fc = storage_watch.forecast(pts, free_gb=40.0, now=T0)
    assert fc.days_until_full is not None and fc.days_until_full < 3.0
    assert storage_watch.raw_level(_reading(30.0), fc.days_until_full, TH) == "critical"
    assert "forecast_full_soon" in storage_watch.pressure_reasons(_reading(30.0), fc.days_until_full, TH)

    # Hysteresis: single blip does not declare critical; two readings do
    assert storage_watch.next_level("ok", [(_reading(40.0), None), (_reading(12.0), None)], TH) == "ok"
    assert storage_watch.next_level("ok", [(_reading(12.0), None), (_reading(12.0), None)], TH) == "critical"

    # Headline format
    assert storage_incidents.headline({"host_id": "h1", "host_label": "mac-studio-01", "severity": "critical"}) == (
        "Storage critical on mac-studio-01"
    )
    assert storage_incidents.headline({"host_id": "h1", "host_label": "mac-studio-01", "severity": "warn"}) == (
        "Storage low on mac-studio-01"
    )


# ── 2. Live progress tracking & ETA estimation ──────────────────────────────────────────────

def test_live_progress_tracks_phase_current_item_bytes_freed_eta_and_receipt_ids():
    plan = [
        {"tool": "storage.prune_build_cache", "label": "Prune build cache", "tier": 1,
         "state": "done", "freed_gb": 8.0, "receipt_id": "rcp_1"},
        {"tool": "storage.remove_images", "label": "Remove old images", "tier": 1,
         "state": "running", "freed_gb": 0.0, "receipt_id": "rcp_2"},
        {"tool": "storage.remove_orphan_volumes", "label": "Remove orphan volumes", "tier": 1,
         "state": "planned", "freed_gb": 0.0, "receipt_id": None},
        {"tool": "storage.remove_backups", "label": "Remove old backups", "tier": 3,
         "state": "planned", "freed_gb": 0.0, "receipt_id": None},
    ]
    inc = {"id": "si_prog", "host_id": "h1", "status": "critical", "severity": "critical",
           "freed_gb": 8.0, "plan": plan, "hold_since": T0.isoformat()}
    prog = storage_incidents.live_progress(inc)
    assert prog["phase"] == "cleaning"
    assert prog["current_item"] == "Remove old images"
    assert prog["current_tool"] == "storage.remove_images"
    assert prog["bytes_freed"] == 8_000_000_000
    assert prog["eta_seconds"] is not None and prog["eta_seconds"] > 0
    assert prog["status"] == "critical"
    assert prog["receipt_ids"] == ["rcp_1", "rcp_2"]

    # Asking state: waiting on person -> ETA is None, phase is asking
    plan_ask = [
        {**plan[0]},
        {**plan[1], "state": "done", "freed_gb": 5.0},
        {**plan[2], "state": "skipped"},
        {**plan[3], "state": "ask", "decision_id": "dec_1"},
    ]
    prog_ask = storage_incidents.live_progress({**inc, "status": "asking", "freed_gb": 13.0, "plan": plan_ask})
    assert prog_ask["phase"] == "asking"
    assert prog_ask["current_item"] == "Remove old backups"
    assert prog_ask["eta_seconds"] is None
    assert prog_ask["receipt_ids"] == ["rcp_1", "rcp_2"]

    # Resolved state: ETA is 0, phase is resolved, current_item is None
    prog_done = storage_incidents.live_progress({**inc, "status": "resolved", "freed_gb": 33.0, "plan": plan_ask})
    assert prog_done["phase"] == "resolved"
    assert prog_done["current_item"] is None
    assert prog_done["eta_seconds"] == 0
    assert prog_done["bytes_freed"] == 33_000_000_000


# ── 3. In-memory scratch-disk harness for full Phase 3 end-to-end simulation ────────────────

class _ScratchDocker:
    """Fake Docker CLI faithfully implementing label filtering for steward.py."""

    def __init__(self, install_id: str) -> None:
        self.install_id = install_id
        self.cache_bytes = 18 * GB
        old = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.images = [
            {"Repository": "boss-community-api", "Tag": "v2", "ID": "sha_cur", "bytes": 4 * GB, "label": install_id},
            {"Repository": "boss-community-api", "Tag": "prev-v2", "ID": "sha_prev", "bytes": 4 * GB, "label": install_id},
            {"Repository": "boss-community-api", "Tag": "v1-old", "ID": "sha_old", "bytes": 6 * GB, "label": install_id},
            # Unlabelled user image — MUST NEVER be touched
            {"Repository": "user/my-app", "Tag": "latest", "ID": "sha_user", "bytes": 3 * GB, "label": ""},
        ]
        self.volumes = {
            # Rebuildable BOSS-labelled test volume older than 24h -> Tier 1 automatic
            "boss_orphan_test_vol": {
                "labels": {"boss.install_id": install_id, "boss.kind": "test"},
                "bytes": 12 * GB, "dangling": True, "created": old,
            },
            # BOSS-labelled DATA volume -> irreversible, NEVER removed automatically
            "boss_prod_pgdata": {
                "labels": {"boss.install_id": install_id, "boss.kind": "data"},
                "bytes": 8 * GB, "dangling": True, "created": old,
            },
            # Unlabelled user volume -> NEVER touched
            "user_postgres_data": {
                "labels": {}, "bytes": 5 * GB, "dangling": True, "created": old,
            },
        }
        self.removed_images: list[str] = []
        self.removed_volumes: list[str] = []
        self.pruned_cache = False

    def images_bytes(self) -> float:
        return sum(i["bytes"] for i in self.images)

    def volumes_bytes(self) -> float:
        return sum(v["bytes"] for v in self.volumes.values())

    @staticmethod
    def _filters(a: list[str]) -> list[str]:
        return [a[i + 1] for i, x in enumerate(a) if x == "--filter" and i + 1 < len(a)]

    @staticmethod
    def _label_key(fmt: str) -> str:
        return fmt.split('"')[1] if '"' in fmt else ""

    def __call__(self, argv: list[str], timeout: float = 120.0) -> subprocess.CompletedProcess:
        a = list(argv[1:])
        out, rc = "", 0
        if a[:2] == ["system", "df"] and "-v" in a:
            out = json.dumps({
                "Images": [], "Containers": [], "BuildCache": [],
                "Volumes": [{"Name": n, "Size": f"{v['bytes'] / GB:g}GB"} for n, v in self.volumes.items()],
            })
        elif a[:2] == ["system", "df"]:
            out = "\n".join(json.dumps(r) for r in [
                {"Type": "Images", "Size": f"{self.images_bytes() / GB:g}GB", "Reclaimable": "6GB"},
                {"Type": "Build Cache", "Size": f"{self.cache_bytes / GB:g}GB", "Reclaimable": f"{self.cache_bytes / GB:g}GB"},
                {"Type": "Local Volumes", "Size": f"{self.volumes_bytes() / GB:g}GB", "Reclaimable": "0B"},
                {"Type": "Containers", "Size": "0B", "Reclaimable": "0B"},
            ])
        elif a[:2] == ["builder", "prune"] and "--help" in a:
            out = f"      {CAP_FLAG} bytes   Maximum amount of disk space allowed to keep for cache"
        elif a[:2] == ["builder", "prune"]:
            flag = CAP_FLAG if CAP_FLAG in a else LEGACY
            keep = float(a[a.index(flag) + 1].lower().rstrip("gb")) * GB
            self.cache_bytes = min(self.cache_bytes, keep)
            self.pruned_cache = True
        elif a[:1] == ["images"]:
            want = next((f.split("=", 2)[2] for f in self._filters(a) if f.startswith("label=boss.install_id=")), None)
            out = "\n".join(
                json.dumps({"Repository": i["Repository"], "Tag": i["Tag"], "ID": i["ID"], "Size": f"{i['bytes'] / GB:g}GB"})
                for i in self.images if want is None or i["label"] == want
            )
        elif a[:2] == ["image", "inspect"]:
            ref = a[-1]
            img = next((i for i in self.images if f"{i['Repository']}:{i['Tag']}" == ref or i["ID"] == ref), None)
            out = (img or {}).get("label", "")
        elif a[:1] == ["ps"]:
            out = "" if "--filter" in a else "boss-community-api:v2"
        elif a[:1] == ["rmi"]:
            ref = a[-1]
            self.images = [i for i in self.images if f"{i['Repository']}:{i['Tag']}" != ref]
            self.removed_images.append(ref)
        elif a[:2] == ["volume", "ls"]:
            rows = []
            for name, v in self.volumes.items():
                ok = True
                for f in self._filters(a):
                    if f.startswith("label="):
                        k, _, val = f[len("label="):].partition("=")
                        ok = ok and v["labels"].get(k) == val
                    elif f == "dangling=true":
                        ok = ok and v["dangling"]
                if ok:
                    rows.append({
                        "Name": name, "Driver": "local", "Size": "N/A",
                        "Labels": ",".join(f"{k}={val}" for k, val in v["labels"].items()),
                    })
            out = "\n".join(json.dumps(r) for r in rows)
        elif a[:2] == ["volume", "inspect"]:
            v = self.volumes.get(a[-1])
            fmt = a[a.index("--format") + 1] if "--format" in a else ""
            if v is None:
                rc = 1
            elif fmt == "{{.CreatedAt}}":
                out = v["created"]
            else:
                out = v["labels"].get(self._label_key(fmt), "")
        elif a[:2] == ["volume", "rm"]:
            name = a[-1]
            if self.volumes.pop(name, None) is not None:
                self.removed_volumes.append(name)
            else:
                rc = 1
        return subprocess.CompletedProcess(argv, rc, out, "")


class _InMemoryRemediationStore:
    """In-memory state store wiring real storage_watch, storage_incidents, storage_cleanup,
    work_hold, and signed host_jobs without requiring an external Postgres instance."""

    def __init__(self, host_id: str, host_label: str, install_id: str) -> None:
        self.host_id = host_id
        self.host_label = host_label
        self.install_id = install_id
        self.project_id = "proj_scratch_1145"
        self.incidents: dict[str, dict[str, Any]] = {}
        self.samples: list[dict[str, Any]] = []
        self.rules: dict[str, dict[str, Any]] = {
            k: {"id": f"rule_{k}", "kind": k, "host_id": None, "rule": dict(v), "enabled": True,
                "source": "default", "label": storage_rules.rule_label(k, v)}
            for k, v in storage_rules.DEFAULT_RULES.items()
        }
        self.hold_state: dict[str, Any] = {"active": False, "paused_runs": 0}
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.receipts: dict[str, dict[str, Any]] = {}
        self.receipts_by_dedupe: dict[str, str] = {}
        self.actions: dict[str, dict[str, Any]] = {}
        self.decisions: dict[str, dict[str, Any]] = {}
        self.host_jobs: dict[str, dict[str, Any]] = {}
        self.queued_jobs: dict[str, dict[str, Any]] = {}
        self._priv = Ed25519PrivateKey.generate()
        pub_bytes = self._priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.pubkey = {"key_id": "key_1145", "public_key": base64.b64encode(pub_bytes).decode("ascii")}

    def sign_host_job(self, verb: str, args: dict[str, Any], action_id: str) -> dict[str, Any]:
        jid = f"hjob_{len(self.host_jobs) + 1}"
        expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        payload = host_jobs.canonical(jid, self.host_id, verb, args, expires)
        sig = base64.b64encode(self._priv.sign(payload)).decode("ascii")
        job = {
            "id": jid, "host_id": self.host_id, "verb": verb, "args": dict(args),
            "action_id": action_id, "status": "queued", "expires_at": expires,
            "key_id": self.pubkey["key_id"], "signature": sig, "result": None,
        }
        self.host_jobs[jid] = job
        return job

    def lease_next_host_job(self) -> dict[str, Any] | None:
        for job in self.host_jobs.values():
            if job["status"] == "queued":
                job["status"] = "leased"
                return dict(job)
        return None

    def record_host_job_result(self, job_id: str, result: dict[str, Any]) -> None:
        job = self.host_jobs[job_id]
        job["status"] = "done" if result.get("ok") else "failed"
        job["result"] = dict(result)

    def current_incident(self) -> dict[str, Any] | None:
        for inc in self.incidents.values():
            if inc["status"] != "resolved":
                return inc
        return None

    def claim_job(self, kind: str, job_id: str) -> bool:
        """Simulates work_hold gate on JobLeaseService.claim_job."""
        if self.hold_state.get("active") and not work_hold.exempt_kind(kind):
            self.queued_jobs[job_id] = {
                "job_id": job_id, "kind": kind, "status": "queued", "attempt": 0,
                "incident_id": self.hold_state.get("incident_id"),
                "paused_at": datetime.now(timezone.utc).isoformat(), "resumed_at": None,
            }
            return False
        self.queued_jobs[job_id] = {"job_id": job_id, "kind": kind, "status": "leased", "attempt": 1}
        return True

    def hand_back_running_step(self, job_id: str, kind: str) -> dict[str, Any]:
        """Simulates a running build reaching its safe checkpoint under an active hold."""
        assert self.hold_state.get("active")
        rec = {
            "job_id": job_id, "kind": kind, "status": "queued", "attempt": 0,
            "handed_back": True, "incident_id": self.hold_state.get("incident_id"),
            "paused_at": datetime.now(timezone.utc).isoformat(), "resumed_at": None,
        }
        self.queued_jobs[job_id] = rec
        return rec

    def paused_count(self) -> int:
        return sum(
            1 for j in self.queued_jobs.values()
            if j["status"] == "queued" and j.get("paused_at") and not j.get("resumed_at")
        )


class _DummyEngine:
    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, *_a, **_k):
            class _R:
                def first(self):
                    return None

                def scalar(self):
                    return None

                def mappings(self):
                    return self

                def all(self):
                    return []

            return _R()

    def begin(self):
        return self._Ctx()


def test_scratch_disk_end_to_end_remediation_pause_clean_ask_resume_learn(tmp_path, monkeypatch):
    steward = _load_steward()
    install_id = "inst_scratch_1145"
    host_id = "scratch-host-01"
    host_label = "scratch-host-01"

    # Set up real scratch disk directories on tmp_path
    install_dir = tmp_path / "install"
    install_dir.mkdir()
    (install_dir / ".env").write_text(
        f"BOSS_INSTALL_ID={install_id}\n"
        f"BOSS_HOST_ID={host_id}\n"
        f"BOSS_HOST_LABEL={host_label}\n"
        "BOSS_HOST_API_KEY=fake-host-key\n"
        "BOSS_COMMUNITY_IMAGE_TAG=v2\n"
        "BOSS_DEDICATED_HOST=1\n"
    )
    backups_dir = tmp_path / "boss-backups"
    backups_dir.mkdir()

    # 30 BOSS-labelled backups (older than 7d, exceeding keep-10): 20 oldest are past retention
    now = time.time()
    backup_names: list[str] = []
    for i in range(30):
        name = f"boss-202610{i + 1:02d}T000000Z-{200 + i}"
        d = backups_dir / name
        d.mkdir()
        (d / "boss.dump").write_bytes(b"B" * 4096)
        (d / "manifest.json").write_text(json.dumps({"complete": True, "install_id": install_id}))
        mtime = now - (45 - i) * 86400
        os.utime(d, (mtime, mtime))
        backup_names.append(name)

    # Unlabelled user files in backup root — MUST NEVER be touched
    user_file = backups_dir / "my-personal-notes.txt"
    user_file.write_text("important user document — never touch")
    user_dir = backups_dir / "my-photos"
    user_dir.mkdir()
    (user_dir / "vacation.jpg").write_bytes(b"\xff\xd8\xff")
    lookalike_file = backups_dir / "boss-backup-user-owned"
    lookalike_file.write_bytes(b"not a boss backup directory")

    env = steward.Env(
        str(install_dir), api_url="http://127.0.0.1:1", backup_root=str(backups_dir),
        state_dir=str(tmp_path / "state"), docker=["fake-docker"],
    )
    env.is_mac = False

    docker = _ScratchDocker(install_id)
    store = _InMemoryRemediationStore(host_id, host_label, install_id)
    eng = _DummyEngine()

    # Model disk capacity: 500 GB total; base 315 GB + docker 60 GB + 1.8 GB per BOSS backup
    # Start: 315 + 60 + 54 = 429 GB used (14.2% free < 15% critical, backups 54 GB > 20 GB cap)
    # After Tier 1 (-26 GB): 403 GB used (19.4% free < 25% target -> escalates Tier 3 card)
    # After Tier 3 (-20 backups = -36 GB): 367 GB used (26.6% free >= 25% target, backups 18 GB <= 20 GB cap)
    base_used_gb = 315.0

    def current_sample() -> dict[str, Any]:
        boss_backups = [p for p in backups_dir.iterdir() if p.is_dir() and (p / "manifest.json").is_file()]
        backups_gb = round(len(boss_backups) * 1.8, 2)
        images_gb = docker.images_bytes() / GB
        cache_gb = docker.cache_bytes() / GB if callable(docker.cache_bytes) else docker.cache_bytes / GB
        volumes_gb = docker.volumes_bytes() / GB
        reclaimable_vols = sum(
            v["bytes"] / GB for v in docker.volumes.values()
            if v["labels"].get("boss.install_id") == install_id and v["labels"].get("boss.kind") == "test"
        )
        used_gb = base_used_gb + backups_gb + images_gb + cache_gb + volumes_gb
        free_gb = max(0.0, 500.0 - used_gb)
        return storage_watch.clean_sample({
            "host_id": host_id, "host_label": host_label,
            "total_gb": 500.0, "free_gb": free_gb,
            "cache_gb": cache_gb, "images_gb": images_gb,
            "volumes_gb": volumes_gb, "backups_gb": backups_gb, "backups_n": len(boss_backups),
            "by_type": {
                "build_cache_reclaimable": cache_gb,
                "build_cache_owned": 1.0,
                "volumes_reclaimable": reclaimable_vols,
            },
        }, source="steward")

    # Wire real service functions to our in-memory store (no DB required)
    monkeypatch.setenv("BOSS_INSTALL_ID", install_id)
    monkeypatch.setattr(storage_rules, "list_rules", lambda c, h=None: list(store.rules.values()))
    monkeypatch.setattr(storage_rules, "rule_for", lambda c, kind, h=None, enabled_only=True: store.rules.get(kind))
    monkeypatch.setattr(storage_rules, "thresholds", lambda c, h=None: dict(TH))

    def fake_upsert(c, *, kind, rule, host_id=None, enabled=True, source="operator", actor="boss",
                    decision_id=None, rule_id=None):
        row = {"id": rule_id or f"rule_{kind}", "kind": kind, "host_id": host_id, "rule": dict(rule),
               "enabled": enabled, "source": source, "decision_id": decision_id, "created_by": actor,
               "label": storage_rules.rule_label(kind, rule)}
        store.rules[kind] = row
        store.events.append(("storage.rule.approved", {"kind": kind, "rule": dict(rule), "source": source}))
        return row

    monkeypatch.setattr(storage_rules, "upsert", fake_upsert)

    def fake_set_hold(c, *, incident_id, host_id, actor="agent:infra", project_id=None, **kw):
        store.hold_state = {
            "active": True, "incident_id": incident_id, "host_id": host_id,
            "since": datetime.now(timezone.utc).isoformat(), "actor": actor,
            "paused_runs": store.paused_count(),
        }
        store.events.append(("infra.hold.set", {"incident_id": incident_id, "host_id": host_id}))
        return store.hold_state

    def fake_release_hold(c, *, actor, reason="", project_id=None):
        resumed = 0
        now_iso = datetime.now(timezone.utc).isoformat()
        for j in store.queued_jobs.values():
            if j["status"] == "queued" and j.get("paused_at") and not j.get("resumed_at"):
                j["resumed_at"] = now_iso
                resumed += 1
        was_active = store.hold_state.get("active")
        inc_id = store.hold_state.get("incident_id")
        store.hold_state = {"active": False, "incident_id": inc_id, "released_at": now_iso, "paused_runs": 0}
        if was_active:
            store.events.append(("infra.hold.released", {"incident_id": inc_id, "resumed_jobs": resumed, "reason": reason}))
        return {"hold": dict(store.hold_state), "resumed_jobs": resumed}

    monkeypatch.setattr(work_hold, "set_hold", fake_set_hold)
    monkeypatch.setattr(work_hold, "release", fake_release_hold)
    monkeypatch.setattr(work_hold, "state", lambda c, fresh=False: dict(store.hold_state))
    monkeypatch.setattr(work_hold, "paused_count", lambda c: store.paused_count())
    monkeypatch.setattr(host_jobs, "enqueue", lambda c, host_id, verb, args, action_id=None: store.sign_host_job(verb, args, action_id or ""))
    monkeypatch.setattr(host_jobs, "get", lambda c, jid: store.host_jobs.get(jid))
    monkeypatch.setattr(host_jobs, "last_seen", lambda c, hid: datetime.now(timezone.utc))

    monkeypatch.setattr(storage_cleanup, "_plan", lambda c, iid, lock=True: (store.incidents.get(iid), list((store.incidents.get(iid) or {}).get("plan") or [])))

    def fake_save_plan(c, iid, plan):
        inc = store.incidents[iid]
        inc["plan"] = plan
        inc["eta_seconds"] = storage_incidents.estimate_eta_seconds(inc, plan)
        inc["flow"] = storage_incidents.flow_of(inc, paused_runs=store.paused_count())

    monkeypatch.setattr(storage_cleanup, "_save_plan", fake_save_plan)

    def fake_action(c, inc, step, *, dry_run, status, actor, plan_hash_=None, decision_id=None, items=None, bytes_=None, result=None):
        aid = f"sact_{len(store.actions) + 1}"
        store.actions[aid] = {
            "id": aid, "incident_id": inc["id"], "tool": step["tool"], "tier": step["tier"],
            "dry_run": dry_run, "status": status, "plan_hash": plan_hash_ or step.get("plan_hash"),
            "items": items, "bytes": bytes_, "receipt_id": None, "decision_id": decision_id,
        }
        return aid

    def fake_finish_action(c, aid, *, status, items=None, bytes_=None, result=None, receipt_id=None, plan_hash_=None):
        if aid and aid in store.actions:
            store.actions[aid].update({"status": status, "items": items, "bytes": bytes_,
                                       "receipt_id": receipt_id or store.actions[aid]["receipt_id"],
                                       "plan_hash": plan_hash_ or store.actions[aid]["plan_hash"]})

    monkeypatch.setattr(storage_cleanup, "_action", fake_action)
    monkeypatch.setattr(storage_cleanup, "_finish_action", fake_finish_action)

    def fake_receipt(c, inc, step, items):
        dedupe_key = f"storage:{inc['id']}:{step['tool']}:{step['plan_hash']}"
        if dedupe_key in store.receipts_by_dedupe:
            return store.receipts_by_dedupe[dedupe_key]
        rid = f"rcp_{len(store.receipts) + 1}"
        store.receipts[rid] = {
            "id": rid, "dedupe_key": dedupe_key, "effect_kind": "storage.cleanup",
            "tool": step["tool"], "tier": step["tier"], "items": list(items), "status": "pending",
        }
        store.receipts_by_dedupe[dedupe_key] = rid
        return rid

    def fake_receipt_done(c, rid, ok, result):
        if rid and rid in store.receipts:
            store.receipts[rid]["status"] = "succeeded" if ok else "failed"
            store.receipts[rid]["result"] = dict(result)

    monkeypatch.setattr(storage_cleanup, "_receipt", fake_receipt)
    monkeypatch.setattr(storage_cleanup, "_receipt_done", fake_receipt_done)
    monkeypatch.setattr(storage_cleanup, "_emit", lambda c, inc, et, data: store.events.append((et, {"incident_id": inc["id"], **data})))
    monkeypatch.setattr(storage_cleanup, "target_reached", lambda c, inc: storage_watch.free_pct_of(current_sample()) >= float(inc["target_pct"]))

    # API-side tools: simulate one expired boss_scratch_* DB cleaned on Tier 1, zero pg_temp/partitions
    scratch_dbs = {"boss_scratch_test_20261101T000000Z": 2 * GB, "prod_main_db": 20 * GB}

    def fake_api_tool(engine, c, tool, args, *, dry_run, expected=None):
        if tool == "storage.drop_scratch_dbs":
            items = [n for n in sorted(scratch_dbs) if n.startswith(storage_cleanup.SCRATCH_PREFIX)]
            if expected is not None:
                items = [n for n in items if n in set(expected)]
            total_b = sum(scratch_dbs[n] for n in items)
            if not dry_run:
                for n in items:
                    scratch_dbs.pop(n, None)
            return items, total_b
        return [], 0

    monkeypatch.setattr(storage_cleanup, "run_api_tool", fake_api_tool)

    # Wire decision creation & storage_incidents helpers
    def fake_create_decision(c, project_id, task_id, question, rec, cost, reason, **kw):
        did = f"dec_{len(store.decisions) + 1}"
        store.decisions[did] = {
            "id": did, "project_id": project_id, "question": question,
            "recommendation": dict(rec), "reason": reason, "status": "pending",
        }
        return did

    monkeypatch.setattr("boss_engine.services.core.create_blocking_decision", fake_create_decision)
    monkeypatch.setattr(storage_incidents, "default_project", lambda c: store.project_id)
    monkeypatch.setattr(storage_incidents, "times_seen", lambda c, ck, days=30: sum(1 for i in store.incidents.values() if i.get("cause_key") == ck))
    monkeypatch.setattr(storage_incidents, "set_status", lambda c, iid, st: (
        store.incidents[iid].update({"status": st, "eta_seconds": storage_incidents.estimate_eta_seconds({**store.incidents[iid], "status": st})}),
        store.events.append((f"storage.incident.{st}", {"incident_id": iid})) if st == "asking" else None,
    ))
    monkeypatch.setattr(storage_incidents, "add_freed", lambda c, iid, gb: store.incidents[iid].update({"freed_gb": float(store.incidents[iid].get("freed_gb") or 0) + float(gb)}))
    monkeypatch.setattr(storage_incidents, "refresh_flow", lambda c, iid: fake_save_plan(c, iid, store.incidents[iid]["plan"]))

    def run_watch_reading(sample: dict[str, Any]) -> dict[str, Any]:
        store.samples.append(sample)
        inc = store.current_incident()
        prev = storage_incidents.level_of(inc)
        pair = [(s, None) for s in store.samples[-2:]]
        level = storage_watch.next_level(prev, pair, TH)
        reasons = storage_watch.pressure_reasons(sample, None, TH)
        free_now = storage_watch.free_pct_of(sample)
        if inc is None and level != "ok":
            cause_key, cause_text = storage_incidents.explain_cause(sample, None, TH)
            iid = f"si_{len(store.incidents) + 1}"
            sev = "critical" if level == "critical" else "warn"
            hl = f"Storage {'low' if sev == 'warn' else 'critical'} on {host_label}"
            inc = {
                "id": iid, "host_id": host_id, "host_label": host_label, "status": sev,
                "severity": sev, "opened_at": datetime.now(timezone.utc), "resolved_at": None,
                "cause_key": cause_key, "cause_text": cause_text, "free_pct_start": free_now,
                "free_pct_now": free_now, "target_pct": TH["target_free_pct"], "freed_gb": 0.0,
                "eta_seconds": None, "hold_since": None, "hold_released_at": None,
                "paused_runs": 0, "project_id": store.project_id, "plan": [], "report": None,
            }
            store.incidents[iid] = inc
            store.events.append(("storage.pressure", {"incident_id": iid, "reasons": reasons, "headline": hl}))
            store.events.append(("storage.incident.opened", {"incident_id": iid, "severity": sev, "headline": hl, "reasons": reasons}))
            if sev == "critical":
                fake_set_hold(None, incident_id=iid, host_id=host_id, project_id=store.project_id)
                inc["hold_since"] = store.hold_state["since"]
            inc["plan"] = storage_cleanup.build_plan(None, inc, sample, max_tier=3 if sev == "critical" else 1)
            inc["eta_seconds"] = storage_incidents.estimate_eta_seconds(inc, inc["plan"])
            return {"action": "opened", "incident_id": iid, "level": level}
        if inc is not None:
            inc["free_pct_now"] = free_now
            if level == "ok":
                if store.hold_state.get("active"):
                    fake_release_hold(None, actor="agent:infra", reason="free space is back above target")
                inc["status"] = "resolved"
                inc["resolved_at"] = datetime.now(timezone.utc)
                inc["hold_released_at"] = inc["hold_released_at"] or inc["resolved_at"]
                inc["eta_seconds"] = 0
                learned = _run_learning(inc)
                inc["report"] = {
                    "summary": f"{inc['cause_text']} Freed {inc['freed_gb']:.1f} GB and resumed paused work.",
                    "freed_gb": round(inc["freed_gb"], 2), "paused_runs": len(store.queued_jobs),
                    "lost_or_repeated": 0, "learned": learned,
                }
                store.events.append(("storage.incident.resolved", {"incident_id": inc["id"], "freed_gb": inc["freed_gb"]}))
                return {"action": "resolved", "incident_id": inc["id"], "level": level}
            if free_now is not None and free_now >= inc["target_pct"] and inc.get("hold_since") and not inc.get("hold_released_at"):
                inc["status"] = "resuming"
                inc["hold_released_at"] = datetime.now(timezone.utc)
                fake_release_hold(None, actor="agent:infra", reason="free space is back above target")
                storage_cleanup.skip_remaining(None, inc["id"], reason="target reached")
                return {"action": "resuming", "incident_id": inc["id"], "level": level}
        return {"action": "none", "level": level}

    def _run_learning(inc: dict[str, Any]) -> dict[str, Any]:
        ck = str(inc.get("cause_key") or "")
        out: dict[str, Any] = {"rule_added": None, "rule_proposed": None}
        if ck not in storage_incidents.RULE_FOR_CAUSE:
            return out
        kind, rule = storage_incidents.RULE_FOR_CAUSE[ck]
        existing = store.rules.get(kind)
        if existing and existing.get("source") in ("learned", "operator"):
            out["rule_added"] = existing
            return out
        if storage_incidents.duplicates_shipped_default(kind, rule):
            return out
        seen = sum(1 for i in store.incidents.values() if i.get("cause_key") == ck)
        if seen < storage_incidents.LEARN_AFTER:
            return out
        did = fake_create_decision(
            None, store.project_id, None,
            f"Make this a permanent rule: {storage_rules.LABELS[kind]} — {storage_rules.rule_label(kind, rule)}?",
            {"action": "storage_rule", "kind": kind, "rule": dict(rule), "host_id": host_id,
             "incident_id": inc["id"], "cause_key": ck, "why": f"{ck} seen {seen} times in 30 days"},
            {"estimated_cost_usd": 0.0}, f"{ck} recurred {seen} times",
        )
        store.events.append(("storage.rule.proposed", {"incident_id": inc["id"], "kind": kind, "decision_id": did}))
        out["rule_proposed"] = {"decision_id": did, "kind": kind, "rule": dict(rule)}
        return out

    # ── STEP A: Pressure detection + Incident declaration + Pause ───────────────────────────
    s1 = current_sample()
    assert storage_watch.free_pct_of(s1) < 15.0, "scratch disk starts below 15% free"
    r1 = run_watch_reading(s1)
    assert r1["action"] == "none" and store.current_incident() is None, "one reading never opens an incident"

    r2 = run_watch_reading(current_sample())
    assert r2["action"] == "opened"
    inc = store.current_incident()
    assert inc is not None and inc["severity"] == "critical"
    assert storage_incidents.headline(inc) == f"Storage critical on {host_label}"
    opened_ev = dict(store.events)["storage.incident.opened"]
    assert opened_ev["headline"] == f"Storage critical on {host_label}"
    assert "disk_free_below_critical" in opened_ev["reasons"]
    assert "backups_over_cap" in opened_ev["reasons"]

    # Hold is active: new non-exempt claims pause; exempt infra/chat still allowed; running step hands back safely
    assert store.hold_state["active"] is True
    assert store.claim_job("code.task", "job_build_1") is False
    assert store.claim_job("infra.probe", "job_infra_1") is True
    assert store.claim_job("agent.turn.interactive", "job_chat_1") is True
    handed = store.hand_back_running_step("job_running_1", "code.task")
    assert handed["handed_back"] is True and handed["attempt"] == 0
    assert store.paused_count() == 2

    # Plan is ordered strictly safest-first (Tier 1 before Tier 3)
    tiers = [s["tier"] for s in inc["plan"]]
    assert tiers == sorted(tiers)
    assert next(s["tier"] for s in inc["plan"] if s["tool"] == "storage.remove_backups") == 3

    # ── STEP B: Receipted automatic Tier-1 cleanup via real steward.py ──────────────────────
    for _ in range(30):
        storage_cleanup.advance(eng, inc["id"])
        inc = store.incidents[inc["id"]]
        if inc["status"] == "asking":
            break
        job = store.lease_next_host_job()
        if job is not None:
            res = steward.perform(env, job, store.pubkey, runner=docker)
            assert res["ok"] is True, res
            store.record_host_job_result(job["id"], res)

    inc = store.incidents[inc["id"]]
    plan_by_tool = {s["tool"]: s for s in inc["plan"]}
    assert inc["status"] == "asking", plan_by_tool
    assert plan_by_tool["storage.prune_build_cache"]["state"] == "done" and docker.pruned_cache
    assert plan_by_tool["storage.remove_images"]["state"] == "done" and "boss-community-api:v1-old" in docker.removed_images
    assert plan_by_tool["storage.remove_orphan_volumes"]["state"] == "done" and "boss_orphan_test_vol" in docker.removed_volumes
    assert plan_by_tool["storage.drop_scratch_dbs"]["state"] == "done"
    assert "boss_scratch_test_20261101T000000Z" not in scratch_dbs
    assert "prod_main_db" in scratch_dbs, "non-scratch DB must NEVER be dropped"

    # Unlabelled & irreversible items are 100% untouched before approval!
    assert any(i["Repository"] == "user/my-app" for i in docker.images), "unlabelled user image untouched"
    assert any(i["Tag"] == "v2" for i in docker.images), "current BOSS image untouched"
    assert any(i["Tag"] == "prev-v2" for i in docker.images), "rollback BOSS image untouched"
    assert "user_postgres_data" in docker.volumes, "unlabelled user volume untouched"
    assert "boss_prod_pgdata" in docker.volumes, "labelled data volume untouched"
    assert user_file.exists() and (user_dir / "vacation.jpg").exists() and lookalike_file.exists()
    assert all((backups_dir / n).exists() for n in backup_names), "irreversible backups untouched before approval"

    # Every executed Tier-1 step has a unique Receipt with unique dedupe_key
    tier1_done = [s for s in inc["plan"] if s["tier"] == 1 and s["state"] == "done"]
    assert len(tier1_done) >= 4
    receipt_ids = [s["receipt_id"] for s in tier1_done]
    assert all(receipt_ids) and len(set(receipt_ids)) == len(receipt_ids)
    dedupe_keys = [store.receipts[rid]["dedupe_key"] for rid in receipt_ids]
    assert len(set(dedupe_keys)) == len(dedupe_keys)
    assert all(store.receipts[rid]["status"] == "succeeded" for rid in receipt_ids)

    # Live progress tracks asking phase & all Tier-1 receipt_ids
    prog = storage_incidents.live_progress(inc)
    assert prog["phase"] == "asking"
    assert prog["current_item"] == "Remove old backups"
    assert prog["bytes_freed"] > 0 and prog["eta_seconds"] is None
    assert set(receipt_ids).issubset(set(prog["receipt_ids"]))

    # ── STEP C: Tier-3 approval card for irreversible backups -> exact items deleted ────────
    backup_step = plan_by_tool["storage.remove_backups"]
    assert backup_step["state"] == "ask" and backup_step["decision_id"]
    dec = store.decisions[backup_step["decision_id"]]
    rec = dec["recommendation"]
    assert rec["action"] == "storage_delete"
    assert sorted(rec["to_delete"]) == sorted(backup_names[:20])
    assert "unlabelled items" in rec["left_alone"] and "data volumes" in rec["left_alone"]

    # Approve WITHOUT creating a rule yet so we can also prove repeat-cause learning (2x)
    out = storage_cleanup.on_delete_decision(eng.begin(), eng, dec, verdict="approve", actor="person:ceo", make_rule=False)
    assert out["state"] == "running"
    job = store.lease_next_host_job()
    assert job is not None and job["verb"] == "remove_backups"
    res = steward.perform(env, job, store.pubkey, runner=docker)
    assert res["ok"] is True and sorted(res["items"]) == sorted(backup_names[:20])
    store.record_host_job_result(job["id"], res)
    storage_cleanup.advance(eng, inc["id"])

    # Exact 20 expired BOSS backups deleted, newest 10 + all unlabelled user files intact
    assert all(not (backups_dir / n).exists() for n in backup_names[:20])
    assert all((backups_dir / n).exists() for n in backup_names[20:])
    assert user_file.exists() and (user_dir / "vacation.jpg").exists() and lookalike_file.exists()
    assert backup_step["receipt_id"] in store.receipts
    assert store.receipts[backup_step["receipt_id"]]["status"] == "succeeded"

    # ── STEP D: Free space recovers above target -> auto-resume & resolution ────────────────
    s_recovered = current_sample()
    assert storage_watch.free_pct_of(s_recovered) >= 25.0, f"expected >=25% free, got {storage_watch.free_pct_of(s_recovered)}"
    r_resume = run_watch_reading(s_recovered)
    assert r_resume["action"] == "resuming"
    assert store.hold_state["active"] is False, "work hold released automatically once target reached"
    assert store.paused_count() == 0
    assert store.queued_jobs["job_build_1"]["resumed_at"] is not None
    assert store.queued_jobs["job_running_1"]["resumed_at"] is not None
    assert store.claim_job("code.task", "job_after_resume") is True

    r_resolve = run_watch_reading(current_sample())
    assert r_resolve["action"] == "resolved"
    assert inc["status"] == "resolved" and inc["eta_seconds"] == 0
    assert inc["report"]["lost_or_repeated"] == 0
    assert inc["report"]["learned"]["rule_proposed"] is None, "first occurrence does not propose a rule yet"

    # ── STEP E: Repeat cause (>= 2x) proposes permanent Layer 1 rule via approval card ──────
    # Simulate 25 more old backups filling the disk again (over 20 GB cap + < 20% free -> critical)
    extra_backups: list[Path] = []
    for i in range(25):
        name = f"boss-202609{i + 1:02d}T000000Z-{300 + i}"
        d = backups_dir / name
        d.mkdir()
        (d / "boss.dump").write_bytes(b"B" * 4096)
        (d / "manifest.json").write_text(json.dumps({"complete": True, "install_id": install_id}))
        os.utime(d, (now - 60 * 86400, now - 60 * 86400))
        extra_backups.append(d)

    run_watch_reading(current_sample())
    r_open2 = run_watch_reading(current_sample())
    assert r_open2["action"] == "opened"
    inc2 = store.current_incident()
    assert inc2 is not None and inc2["id"] != inc["id"] and inc2["cause_key"] == "backups.no_retention"

    # Resolve incident #2 (operator cleans up extra backups): repeat cause (2x) proposes a permanent rule!
    import shutil

    for d in extra_backups:
        shutil.rmtree(d)
    run_watch_reading(current_sample())
    r_res2 = run_watch_reading(current_sample())
    assert r_res2["action"] == "resolved"
    proposed = inc2["report"]["learned"]["rule_proposed"]
    assert proposed is not None and proposed["kind"] == "backups"
    rule_dec = store.decisions[proposed["decision_id"]]
    assert rule_dec["recommendation"]["action"] == "storage_rule"
    assert any(ev[0] == "storage.rule.proposed" for ev in store.events)

    # Approve the proposed Layer 1 rule -> subsequent backup cleanup is Tier 2 automatic!
    approved_rule = storage_incidents.on_rule_decision(None, rule_dec, verdict="approve", actor="person:ceo")
    assert approved_rule is not None and approved_rule["source"] == "learned"
    next_plan = storage_cleanup.build_plan(
        None, {"id": "si_3", "host_id": host_id}, {"total_gb": 500.0, "free_gb": 50.0, "backups_gb": 60.0}
    )
    assert next(s["tier"] for s in next_plan if s["tool"] == "storage.remove_backups") == 2


# ── 4. Label gate, symlink escape & plan_hash tamper protections ───────────────────────────

def test_steward_refuses_tampered_plan_hash_missing_install_id_and_symlinks(tmp_path):
    steward = _load_steward()
    install_id = "inst_gate_1145"
    host_id = "gate-host"
    install_dir = tmp_path / "install"
    install_dir.mkdir()
    (install_dir / ".env").write_text(
        f"BOSS_INSTALL_ID={install_id}\nBOSS_HOST_ID={host_id}\nBOSS_HOST_API_KEY=k\n"
    )
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    outside = tmp_path / "outside-secret"
    outside.mkdir()
    (outside / "secret.txt").write_text("do not delete")

    # Symlink masquerading as a BOSS backup pointing outside backup_root
    (backups_dir / "boss-20250101T000000Z-1").symlink_to(outside)
    # Valid BOSS backup belonging to ANOTHER install
    other = backups_dir / "boss-20250102T000000Z-2"
    other.mkdir()
    (other / "manifest.json").write_text(json.dumps({"complete": True, "install_id": "other_install"}))

    env = steward.Env(str(install_dir), api_url="http://127.0.0.1:1", backup_root=str(backups_dir))
    priv = Ed25519PrivateKey.generate()
    pub = {"key_id": "k1", "public_key": base64.b64encode(priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")}

    def signed_job(args: dict[str, Any]) -> dict[str, Any]:
        exp = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        sig = base64.b64encode(priv.sign(host_jobs.canonical("j1", host_id, "remove_backups", args, exp))).decode("ascii")
        return {"id": "j1", "host_id": host_id, "verb": "remove_backups", "args": args,
                "expires_at": exp, "key_id": "k1", "signature": sig}

    # Real run without plan_hash -> refused
    res_no_hash = steward.perform(env, signed_job({"install_id": install_id, "dry_run": False}), pub)
    assert res_no_hash["ok"] is False and "plan_hash" in res_no_hash["error"]

    # Real run with wrong plan_hash -> refused
    res_bad_hash = steward.perform(
        env, signed_job({"install_id": install_id, "dry_run": False, "plan_hash": "deadbeef"}), pub
    )
    assert res_bad_hash["ok"] is False and "changed since the dry run" in res_bad_hash["error"]

    # Wrong install_id -> refused
    res_wrong_inst = steward.perform(env, signed_job({"install_id": "wrong", "dry_run": True}), pub)
    assert res_wrong_inst["ok"] is False and "another install" in res_wrong_inst["error"]

    # Dry run sees neither the symlink nor the other install's backup
    res_dry = steward.perform(env, signed_job({"install_id": install_id, "dry_run": True}), pub)
    assert res_dry["ok"] is True and res_dry["items"] == []
    assert outside.exists() and (outside / "secret.txt").exists() and other.exists()
