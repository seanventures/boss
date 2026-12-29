"""Comprehensive tests for BOSSAPP-1524: High-Availability Control Plane & Helm Chart (v1.3.1)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from boss_engine.services.ha_control_plane import (
    BudgetGovernorState,
    HAClusterConfig,
    LeaderElector,
    PostgresLeaseBackend,
    SINGLETON_TICK_FAMILIES,
    StaleLeaderError,
    VersionPoolDemand,
    advisory_lock_key_for_family,
    compute_worker_scaling_decision,
    simulate_replica_failover,
    validate_ha_readiness,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HELM_DIR = REPO_ROOT / "deploy" / "helm" / "boss"
# The chart is the release this tree is: the VERSION file (scripts/version_stamps.py).
RELEASE = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
TEMPLATES_DIR = HELM_DIR / "templates"

REQUIRED_CHART_FILES = (
    "Chart.yaml",
    "values.yaml",
    "values-ha.yaml",
    "README.md",
    "templates/_helpers.tpl",
    "templates/serviceaccount.yaml",
    "templates/configmap.yaml",
    "templates/api-deployment.yaml",
    "templates/worker-deployment.yaml",
    "templates/worker-version-pool.yaml",
    "templates/hpa-keda.yaml",
    "templates/pdb.yaml",
    "templates/service.yaml",
    "templates/ingress.yaml",
    "templates/networkpolicy.yaml",
)

# Regexes that must NEVER match any file inside deploy/helm/boss/
SECRET_LEAK_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"postgres(?:ql)?(?:\+\w+)?://[^:\s]+:(?!<PASSWORD>|\$\{)[^\s@'\"]{4,}@"),
    re.compile(r"rediss?://[^:\s]*:(?!<PASSWORD>|\$\{)[^\s@'\"]{4,}@"),
    re.compile(r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY"),
)


def _read_chart(relpath: str) -> str:
    return (HELM_DIR / relpath).read_text(encoding="utf-8")


# ==============================================================================
# 1. Helm Chart Validation Tests
# ==============================================================================


class TestHelmChart1524:
    def test_all_required_chart_files_exist(self) -> None:
        missing = [rel for rel in REQUIRED_CHART_FILES if not (HELM_DIR / rel).is_file()]
        assert missing == [], f"Missing Helm chart files: {missing}"

    def test_chart_yaml_metadata_targets_v1_3_1(self) -> None:
        chart = yaml.safe_load(_read_chart("Chart.yaml"))
        assert chart["apiVersion"] == "v2"
        assert chart["name"] == "boss"
        assert str(chart["version"]) == RELEASE
        assert str(chart["appVersion"]) == RELEASE
        assert chart["type"] == "application"
        assert chart["annotations"]["boss.ai/ticket"] == "BOSSAPP-1524"
        assert chart["annotations"]["boss.ai/code-version-pinning"] == "BOSSAPP-1518"

    def test_values_yaml_stock_defaults_and_sizing_profiles(self) -> None:
        values = yaml.safe_load(_read_chart("values.yaml"))
        assert values["deploymentProfile"] == "single"
        assert set(values["sizingProfiles"].keys()) >= {"small", "medium", "enterprise"}
        assert values["api"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
        assert values["api"]["probes"]["readiness"]["enabled"] is True
        assert values["api"]["probes"]["readiness"]["path"] == "/health"
        assert values["api"]["probes"]["liveness"]["enabled"] is True
        assert values["api"]["securityContext"]["runAsNonRoot"] is True
        assert values["api"]["securityContext"]["allowPrivilegeEscalation"] is False
        assert values["api"]["securityContext"]["readOnlyRootFilesystem"] is True
        assert "ALL" in values["api"]["securityContext"]["capabilities"]["drop"]
        assert values["worker"]["terminationGracePeriodSeconds"] == 120
        assert values["worker"]["securityContext"]["runAsNonRoot"] is True
        assert values["externalPostgres"]["external"] is True
        assert values["externalPostgres"]["pgbouncerPoolMode"] != "transaction"
        assert values["secrets"]["masterKeyAutocreate"] is False
        assert values["autoscaling"]["budgetGovernor"]["enabled"] is True
        assert values["autoscaling"]["budgetGovernor"]["overrideAutoscaler"] is True
        assert values["autoscaling"]["budgetGovernor"]["redStateMaxReplicas"] == 0
        assert values["pdb"]["api"]["enabled"] is True
        assert values["pdb"]["worker"]["enabled"] is True

    def test_values_ha_yaml_production_ha_profile(self) -> None:
        ha = yaml.safe_load(_read_chart("values-ha.yaml"))
        assert ha["deploymentProfile"] == "ha"
        assert ha["api"]["replicaCount"] == 3
        assert ha["worker"]["replicaCount"] == 4
        assert ha["worker"]["codeVersion"] == RELEASE
        assert ha["worker"]["terminationGracePeriodSeconds"] == 120
        assert ha["api"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
        assert ha["api"]["affinity"]["podAntiAffinity"] == "hard"
        assert ha["externalPostgres"]["external"] is True
        assert ha["externalRedis"]["enabled"] is True
        assert ha["externalRedis"]["external"] is True
        assert ha["secrets"]["masterKeyAutocreate"] is False
        assert ha["pdb"]["api"]["enabled"] is True
        assert ha["pdb"]["api"]["minAvailable"] >= 2
        assert ha["pdb"]["worker"]["enabled"] is True
        assert ha["pdb"]["worker"]["minAvailable"] >= 2
        assert ha["autoscaling"]["api"]["enabled"] is True
        assert ha["autoscaling"]["keda"]["enabled"] is True
        assert ha["autoscaling"]["budgetGovernor"]["enabled"] is True
        assert ha["autoscaling"]["budgetGovernor"]["overrideAutoscaler"] is True
        assert ha["autoscaling"]["budgetGovernor"]["redStateMaxReplicas"] == 0
        assert len(ha["workerVersionPools"]) >= 1
        assert ha["workerVersionPools"][0]["version"] == RELEASE
        assert ha["workerVersionPools"][0]["imageTag"] == RELEASE

    def test_all_templates_have_balanced_go_template_delimiters_and_blocks(self) -> None:
        opener_re = re.compile(r"\{\{-?\s*(?:if|range|with|define)\b")
        closer_re = re.compile(r"\{\{-?\s*end\b")
        for path in sorted(TEMPLATES_DIR.iterdir()):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            assert text.count("{{") == text.count("}}"), (
                f"Unbalanced '{{{{' / '}}}}' in {path.name}"
            )
            opens = len(opener_re.findall(text))
            closes = len(closer_re.findall(text))
            assert opens == closes, (
                f"Unbalanced Go template blocks in {path.name}: "
                f"{opens} openers vs {closes} end tags"
            )

    def test_api_deployment_security_probes_rolling_update_and_wiring(self) -> None:
        api_tpl = _read_chart("templates/api-deployment.yaml")
        assert "kind: Deployment" in api_tpl
        assert "maxUnavailable:" in api_tpl
        assert "readinessProbe:" in api_tpl
        assert "livenessProbe:" in api_tpl
        assert "startupProbe:" in api_tpl
        assert "podAntiAffinity:" in api_tpl
        assert "securityContext:" in api_tpl
        assert "DATABASE_URL" in api_tpl
        assert "REDIS_URL" in api_tpl
        assert "secretKeyRef:" in api_tpl
        assert "fieldPath: metadata.name" in api_tpl
        assert "privileged: true" not in api_tpl
        assert "docker.sock" not in api_tpl

    def test_worker_deployment_lease_drain_and_unique_worker_id(self) -> None:
        worker_tpl = _read_chart("templates/worker-deployment.yaml")
        assert "kind: Deployment" in worker_tpl
        assert "terminationGracePeriodSeconds:" in worker_tpl
        assert "BOSS_WORKER_ID" in worker_tpl
        assert "fieldPath: metadata.name" in worker_tpl
        assert "community-worker-1" not in worker_tpl
        assert "worker-local" not in worker_tpl
        assert "BOSS_LEASE_TTL_SECONDS" in worker_tpl
        assert "BOSS_LEASE_HEARTBEAT_SECONDS" in worker_tpl
        assert "BOSS_SELF_FENCE_SECONDS" in worker_tpl
        assert "DATABASE_URL" in worker_tpl
        assert "REDIS_URL" in worker_tpl
        assert "secretKeyRef:" in worker_tpl
        assert "securityContext:" in worker_tpl
        assert "privileged: true" not in worker_tpl
        assert "docker.sock" not in worker_tpl

    def test_worker_version_pool_ties_to_bossapp_1518(self) -> None:
        pool_tpl = _read_chart("templates/worker-version-pool.yaml")
        assert ".Values.workerVersionPools" in pool_tpl
        assert "BOSSAPP-1518" in pool_tpl
        assert "BOSS_PINNED_CODE_VERSION" in pool_tpl
        assert "BOSS_WORKER_POOL_VERSION" in pool_tpl
        assert "BOSS_WORKER_POOL_DRAINING" in pool_tpl
        assert "terminationGracePeriodSeconds:" in pool_tpl
        assert "ScaledObject" in pool_tpl
        assert "boss.budgetGovernorAnnotations" in pool_tpl
        assert "status IN ('red', 'exhausted')" in pool_tpl
        assert "securityContext:" in pool_tpl

    def test_hpa_keda_and_pdb_and_network_manifests(self) -> None:
        hpa_tpl = _read_chart("templates/hpa-keda.yaml")
        assert "kind: HorizontalPodAutoscaler" in hpa_tpl
        assert "kind: ScaledObject" in hpa_tpl
        assert "kind: TriggerAuthentication" in hpa_tpl
        assert "boss.budgetGovernorAnnotations" in hpa_tpl
        assert "status IN ('red', 'exhausted')" in hpa_tpl

        pdb_tpl = _read_chart("templates/pdb.yaml")
        assert pdb_tpl.count("kind: PodDisruptionBudget") == 2
        assert "app.kubernetes.io/component: api" in pdb_tpl
        assert "app.kubernetes.io/component: worker" in pdb_tpl

        svc_tpl = _read_chart("templates/service.yaml")
        assert "kind: Service" in svc_tpl

        ing_tpl = _read_chart("templates/ingress.yaml")
        assert "kind: Ingress" in ing_tpl

        np_tpl = _read_chart("templates/networkpolicy.yaml")
        assert np_tpl.count("kind: NetworkPolicy") == 2
        assert "ingress: []" in np_tpl  # default deny ingress on workers

        sa_tpl = _read_chart("templates/serviceaccount.yaml")
        assert "kind: ServiceAccount" in sa_tpl
        assert "automountServiceAccountToken:" in sa_tpl

        cm_tpl = _read_chart("templates/configmap.yaml")
        assert "kind: ConfigMap" in cm_tpl
        assert "BOSS_MASTER_KEY_AUTOCREATE" in cm_tpl
        assert "BOSS_BUDGET_GOVERNOR_OVERRIDE_AUTOSCALER" in cm_tpl
        assert "DATABASE_URL" not in cm_tpl  # Secrets must never be in ConfigMap
        assert "REDIS_URL" not in cm_tpl

    def test_zero_hardcoded_secrets_in_helm_chart(self) -> None:
        for path in sorted(HELM_DIR.rglob("*")):
            if not path.is_file():
                continue
            content = path.read_text(encoding="utf-8")
            for pattern in SECRET_LEAK_PATTERNS:
                match = pattern.search(content)
                assert match is None, (
                    f"Potential hardcoded secret matched in {path.relative_to(HELM_DIR)}: "
                    f"{match.group(0)!r}"
                )

    def test_readme_covers_install_external_deps_sizing_upgrade_and_failover(self) -> None:
        readme = _read_chart("README.md")
        assert f"(`v{RELEASE}`)" in readme
        assert "2.0.0" not in readme
        assert "helm upgrade --install" in readme
        assert "values-ha.yaml" in readme
        assert "PostgreSQL" in readme
        assert "Redis" in readme
        for profile in ("small", "medium", "enterprise"):
            assert profile in readme.lower()
        assert "BOSSAPP-1518" in readme
        assert "Zero-Downtime Rolling Upgrade" in readme
        assert "Failover" in readme


# ==============================================================================
# 2. LeaderElector Fencing, Renewal, Expiry Takeover & Stale-Leader Tests
# ==============================================================================


class TestLeaderElector:
    def test_advisory_lock_key_is_deterministic_signed_int64(self) -> None:
        k1 = advisory_lock_key_for_family("schedule_ticks")
        k2 = advisory_lock_key_for_family("SCHEDULE_TICKS")
        k3 = advisory_lock_key_for_family("backup_scheduler")
        assert k1 == k2
        assert k1 != k3
        assert -(2**63) <= k1 <= (2**63 - 1)
        assert "schedule_ticks" in SINGLETON_TICK_FAMILIES
        assert "retention_sweeps" in SINGLETON_TICK_FAMILIES
        assert "backup_scheduler" in SINGLETON_TICK_FAMILIES

    def test_single_leader_exclusivity_and_heartbeat_renewal(self) -> None:
        now = [datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)]
        elector = LeaderElector(
            ttl_seconds=30,
            heartbeat_interval_seconds=10,
            clock=lambda: now[0],
        )

        lease_a = elector.acquire("api-1", family="schedule_ticks")
        assert lease_a is not None
        assert lease_a.fencing_token == 1
        assert lease_a.holder_id == "api-1"

        # Rival replica cannot steal live lease
        assert elector.acquire("api-2", family="schedule_ticks") is None

        # Heartbeat renewal extends expiry while preserving fencing token
        now[0] += timedelta(seconds=15)
        renewed = elector.renew(lease_a)
        assert renewed is not None
        assert renewed.fencing_token == lease_a.fencing_token == 1
        assert renewed.expires_at > lease_a.expires_at
        assert elector.verify_fence("schedule_ticks", "api-1", 1) is True

        # Still cannot be stolen at t=35s because renewal pushed expiry to t=45s
        now[0] += timedelta(seconds=20)
        assert elector.acquire("api-2", family="schedule_ticks") is None

    def test_expiry_takeover_monotonic_tokens_and_stale_leader_refusal(self) -> None:
        now = [datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)]
        elector = LeaderElector(
            ttl_seconds=30,
            heartbeat_interval_seconds=10,
            clock=lambda: now[0],
        )

        lease_a = elector.acquire("api-1", family="retention_sweeps")
        assert lease_a is not None
        assert lease_a.fencing_token == 1

        # Advance past TTL -> Replica B takes over with strictly higher token
        now[0] += timedelta(seconds=31)
        lease_b = elector.acquire("api-2", family="retention_sweeps")
        assert lease_b is not None
        assert lease_b.holder_id == "api-2"
        assert lease_b.fencing_token == 2

        # Stale leader A is refused on renewal, release, verify_fence, and execute_fenced
        assert elector.renew(lease_a) is None
        assert elector.release(lease_a) is False
        assert elector.verify_fence("retention_sweeps", "api-1", 1) is False

        executed: list[str] = []
        with pytest.raises(StaleLeaderError):
            elector.execute_fenced(lease_a, lambda _l: executed.append("stale"))
        assert executed == []

        # Active leader B executes cleanly
        res = elector.execute_fenced(
            lease_b, lambda lease: f"ran:{lease.holder_id}:{lease.fencing_token}"
        )
        assert res == "ran:api-2:2"

        # Voluntary release + re-acquire increments fencing token strictly again (2 -> 3)
        assert elector.release(lease_b) is True
        lease_c = elector.acquire("api-1", family="retention_sweeps")
        assert lease_c is not None
        assert lease_c.fencing_token == 3

    def test_independent_families_and_self_fencing(self) -> None:
        now = [datetime(2026, 12, 1, 11, 0, 0, tzinfo=timezone.utc)]
        elector = LeaderElector(
            ttl_seconds=60,
            heartbeat_interval_seconds=15,
            self_fence_after_seconds=30,
            clock=lambda: now[0],
        )
        l_sched = elector.acquire("api-1", family="schedule_ticks")
        l_backup = elector.acquire("api-2", family="backup_scheduler")
        assert l_sched is not None and l_backup is not None
        assert l_sched.holder_id == "api-1"
        assert l_backup.holder_id == "api-2"

        # Without heartbeat for 30s, self-fencing trips before 60s TTL expires
        now[0] += timedelta(seconds=30)
        assert elector.is_self_fenced(l_sched) is True
        with pytest.raises(StaleLeaderError, match="self-fenced"):
            elector.execute_fenced(l_sched, lambda _l: "should-not-run")

    def test_postgres_lease_backend_uses_advisory_xact_lock_and_fenced_sql(self) -> None:
        executed_sql: list[tuple[str, dict[str, Any]]] = []
        t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

        class _FakeResult:
            def __init__(self, scalar_val: Any = None, mapping_row: Any = None, rowcount: int = 1):
                self._scalar = scalar_val
                self._row = mapping_row
                self.rowcount = rowcount

            def scalar(self) -> Any:
                return self._scalar

            def mappings(self) -> "_FakeResult":
                return self

            def first(self) -> Any:
                return self._row

        class _FakeConnection:
            def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
                sql_str = str(stmt)
                executed_sql.append((sql_str, dict(params or {})))
                if "pg_try_advisory_xact_lock" in sql_str:
                    return _FakeResult(scalar_val=True)
                if "INSERT INTO ha_scheduler_leases" in sql_str:
                    return _FakeResult(
                        mapping_row={
                            "family": params["family"],
                            "holder_id": params["holder_id"],
                            "fencing_token": 7,
                            "acquired_at": t0,
                            "last_heartbeat_at": t0,
                            "expires_at": t0 + timedelta(seconds=30),
                        }
                    )
                if "UPDATE ha_scheduler_leases" in sql_str and "RETURNING" in sql_str:
                    return _FakeResult(
                        mapping_row={
                            "family": params["family"],
                            "holder_id": params["holder_id"],
                            "fencing_token": params["token"],
                            "acquired_at": t0,
                            "last_heartbeat_at": t0 + timedelta(seconds=10),
                            "expires_at": t0 + timedelta(seconds=40),
                        }
                    )
                return _FakeResult(rowcount=1)

        backend = PostgresLeaseBackend(_FakeConnection())  # type: ignore[arg-type]
        elector = LeaderElector(
            ttl_seconds=30,
            heartbeat_interval_seconds=10,
            backend=backend,
            clock=lambda: t0,
        )
        lease = elector.acquire("api-pg-1", family="backup_scheduler")
        assert lease is not None
        assert lease.fencing_token == 7
        assert any("pg_try_advisory_xact_lock" in s for s, _ in executed_sql)
        assert any("INSERT INTO ha_scheduler_leases" in s for s, _ in executed_sql)

        renewed = elector.renew(lease, now=t0 + timedelta(seconds=10))
        assert renewed is not None
        assert renewed.fencing_token == 7
        assert any("fencing_token = :token" in s for s, _ in executed_sql)
        assert elector.release(renewed) is True


# ==============================================================================
# 3. Budget-Governor-Wins Autoscaling Tests
# ==============================================================================


class TestBudgetGovernorAutoscaling:
    def test_queue_depth_and_per_version_pool_scaling_when_budget_green(self) -> None:
        decision = compute_worker_scaling_decision(
            queue_depth=25,
            current_replicas=2,
            min_replicas=1,
            max_replicas=12,
            target_jobs_per_worker=5,
            budget=BudgetGovernorState(
                budget_state="green",
                remaining_usd_micros=50_000_000,
                concurrency_ceiling=12,
            ),
            version_pools=[
                VersionPoolDemand(
                    code_version="1.3.1",
                    queue_depth=20,
                    inflight_runs=2,
                    current_replicas=2,
                    is_current_version=True,
                ),
                VersionPoolDemand(
                    code_version="1.3.0",
                    queue_depth=5,
                    inflight_runs=1,
                    current_replicas=1,
                    is_current_version=False,
                ),
                VersionPoolDemand(
                    code_version="1.2.9",
                    queue_depth=0,
                    inflight_runs=0,
                    current_replicas=1,
                    is_current_version=False,
                ),
            ],
        )
        assert decision.budget_governor_clamped is False
        assert decision.desired_replicas == 5
        assert decision.action == "scale_up"
        assert decision.version_pools["1.3.1"].desired_replicas == 4
        assert decision.version_pools["1.3.0"].desired_replicas == 1
        assert decision.version_pools["1.2.9"].desired_replicas == 0
        assert decision.version_pools["1.2.9"].drain_eligible is True
        assert decision.invariants_verified["budget_governor_wins"] is True
        assert decision.invariants_verified["pool_sum_within_ceiling"] is True

    @pytest.mark.parametrize(
        "budget_kwargs",
        [
            {"budget_state": "red", "remaining_usd_micros": 10_000_000},
            {"budget_state": "exhausted", "remaining_usd_micros": 0},
            {"budget_state": "green", "remaining_usd_micros": 0},
            {"budget_state": "green", "remaining_usd_micros": -500},
            {"budget_state": "green", "allow_scale_up": False},
        ],
    )
    def test_budget_governor_always_wins_over_huge_queue_and_min_replicas(
        self, budget_kwargs: dict[str, Any]
    ) -> None:
        decision = compute_worker_scaling_decision(
            queue_depth=500,
            current_replicas=6,
            min_replicas=4,
            max_replicas=32,
            target_jobs_per_worker=5,
            budget=BudgetGovernorState(**budget_kwargs),
            version_pools={"1.3.1": 400, "1.3.0": 100},
            current_code_version="1.3.1",
        )
        assert decision.raw_desired_replicas == 32
        assert decision.desired_replicas == 0
        assert decision.action == "clamp_to_zero"
        assert decision.budget_governor_clamped is True
        assert "budget_governor_override" in decision.audit_reason
        assert all(p.desired_replicas == 0 for p in decision.version_pools.values())
        assert decision.invariants_verified["budget_governor_wins"] is True
        assert decision.invariants_verified["pool_sum_within_ceiling"] is True

    def test_concurrency_ceiling_and_orange_throttle_clamp_autoscaler(self) -> None:
        # Concurrency ceiling caps both global desired and version pool sum
        capped = compute_worker_scaling_decision(
            queue_depth=100,
            current_replicas=2,
            min_replicas=1,
            max_replicas=20,
            target_jobs_per_worker=5,
            budget=BudgetGovernorState(
                budget_state="green",
                remaining_usd_micros=100_000_000,
                concurrency_ceiling=3,
            ),
            version_pools={"1.3.1": 80, "1.3.0": 20},
            current_code_version="1.3.1",
        )
        assert capped.raw_desired_replicas == 20
        assert capped.desired_replicas == 3
        assert capped.budget_governor_clamped is True
        assert "concurrency_ceiling" in capped.audit_reason
        assert sum(p.desired_replicas for p in capped.version_pools.values()) <= 3
        assert capped.invariants_verified["budget_governor_wins"] is True
        assert capped.invariants_verified["pool_sum_within_ceiling"] is True

        # Orange state blocks scale-up above current replicas
        throttled = compute_worker_scaling_decision(
            queue_depth=100,
            current_replicas=4,
            min_replicas=1,
            max_replicas=20,
            target_jobs_per_worker=5,
            budget=BudgetGovernorState(budget_state="orange"),
        )
        assert throttled.desired_replicas == 4
        assert throttled.action == "hold"
        assert throttled.budget_governor_clamped is True
        assert "budget_governor_throttle" in throttled.audit_reason


# ==============================================================================
# 4. HA Readiness Profile Validator Tests
# ==============================================================================


class TestHAReadinessValidator:
    def test_valid_ha_profile_passes(self) -> None:
        report = validate_ha_readiness(
            HAClusterConfig(
                deployment_profile="ha",
                api_replicas=3,
                worker_replicas=4,
                database_url="postgresql+psycopg://boss_app:x@boss-pg-ha.db.internal:5432/boss",
                pgbouncer_pool_mode="none",
                redis_url="rediss://boss-redis-ha.cache.internal:6379/0",
                pubsub_backend="redis",
                session_store="postgres",
                keyring_provider="k8s_secret",
                master_key_autocreate=False,
                artifact_store_backend="s3",
                readiness_probes_enabled=True,
                liveness_probes_enabled=True,
                pdb_enabled=True,
                rolling_update_max_unavailable=0,
                worker_id_template="$(POD_NAME)",
                lease_ttl_seconds=60,
                heartbeat_interval_seconds=15,
                self_fence_after_seconds=30,
            )
        )
        assert report.ready is True
        assert report.errors == []
        assert report.warnings == []

    def test_ha_validator_catches_all_single_instance_assumptions(self) -> None:
        report = validate_ha_readiness(
            HAClusterConfig(
                deployment_profile="ha",
                api_replicas=1,
                worker_replicas=3,
                database_url="postgresql+psycopg://boss:x@localhost:5432/boss",
                pgbouncer_pool_mode="transaction",
                redis_url="redis://127.0.0.1:6379/0",
                pubsub_backend="redis",
                session_store="memory",
                keyring_provider="local_file",
                master_key_autocreate=True,
                artifact_store_backend="local_disk",
                readiness_probes_enabled=False,
                liveness_probes_enabled=False,
                pdb_enabled=False,
                rolling_update_max_unavailable=1,
                worker_id_template="community-worker-1",
                lease_ttl_seconds=30,
                heartbeat_interval_seconds=30,
                self_fence_after_seconds=45,
            )
        )
        assert report.ready is False
        failed_codes = {c.code for c in report.checks if not c.passed}
        assert {
            "ha.api_replicas",
            "ha.external_postgres",
            "ha.pgbouncer_pool_mode",
            "ha.shared_pubsub",
            "ha.shared_sessions",
            "ha.shared_keyring",
            "ha.probes_enabled",
            "ha.unique_worker_ids",
            "ha.lease_and_self_fence_timing",
        }.issubset(failed_codes)
        assert len(report.errors) >= 9

    def test_single_profile_does_not_block_laptop_install(self) -> None:
        report = validate_ha_readiness(
            {
                "deployment_profile": "single",
                "api_replicas": 1,
                "worker_replicas": 1,
                "database_url": "postgresql+psycopg://boss:x@localhost:5432/boss",
                "keyring_provider": "local_file",
                "master_key_autocreate": True,
            }
        )
        assert report.ready is True
        assert report.errors == []


# ==============================================================================
# 5. Chaos / Kill-Replica Mid-Build Failover Simulation Tests
# ==============================================================================


class TestChaosReplicaFailover:
    @pytest.mark.parametrize("kill_step_index", [0, 1, 2, 3])
    def test_kill_replica_mid_build_zero_drops_zero_duplicate_receipts(
        self, kill_step_index: int
    ) -> None:
        report = simulate_replica_failover(
            num_runs=6,
            steps_per_run=("plan", "implement", "verify", "publish_pr"),
            kill_after_step_index=kill_step_index,
            lease_ttl_seconds=60,
            scheduler_ttl_seconds=30,
            code_version="1.3.1",
            simulate_zombie_write=True,
        )
        assert report.passed is True
        assert report.total_runs == 6
        assert report.completed_runs == 6
        assert report.dropped_runs == 0
        assert report.duplicate_receipts == 0
        assert report.duplicate_budget_reservations == 0
        assert report.completed_steps_repeated == 0
        assert report.reclaimed_runs == 6
        assert report.failover_leader_token > report.initial_leader_token
        assert report.stale_writes_rejected >= 6
        assert len(report.receipts) == 6 * 4
        # Every receipt has a globally unique dedupe_key
        dedupe_keys = [r["dedupe_key"] for r in report.receipts]
        assert len(dedupe_keys) == len(set(dedupe_keys))
        # Audit timeline records SIGKILL, failover takeover, and zombie fencing
        event_kinds = {ev["kind"] for ev in report.timeline}
        assert {
            "leader.acquired",
            "chaos.replica_sigkill",
            "leader.failover_acquired",
            "step.fenced_reject",
            "leader.stale_tick_rejected",
            "step.checkpointed",
        }.issubset(event_kinds)
