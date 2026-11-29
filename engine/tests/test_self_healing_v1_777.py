"""BOSSAPP-777 — Self-healing v1: all 6 battle-test replay scenarios + core invariants.

Covers all 5 capabilities (Wake, Route, Act, Approve within limits, Verify) and both
critical fixes (subscription budget headroom/cap isolation, CLI sign-out `loggedIn: false`
immediate red status + single operator escalation):

  1. Repo symlink breaks build scan -> Shepherd escalates -> Captain wakes -> self-fix
     requested -> delegated approval (tier <= 2, delegate-of-person) -> installed & verified
     (waking Captain) -> build retries -> escalation closes ONLY after verification.
  2. Build on never-pushed branch fails 3x identically -> "retry is pointless" escalation ->
     Captain cancels workflow/run & starts fresh build on project repo + default branch
     (never extending unpushed branch).
  3. P0 task-less self-fix held by orange budget > 10m -> starved-work escalation ->
     Captain raises priority (honoured by jobs.py orange_defers_non_critical_work!) or
     proposes a one-click Pace/daily-cap decision card; plus budget.py subscription
     reservations/usage never count against money cap or hold money headroom.
  4. Sandbox can't log in to Claude ("fix:" hint) -> escalated (blind spot closed) ->
     protected-path self-fix prepares patch + tests as tier-3 PR instead of refusing,
     and delegates are hard-blocked from approving it.
  5. Model signed out (`loggedIn: false`) -> status goes red within one check (never
     "Working") and triggers an immediate single operator escalation (told once).
  6. Engineering Captain monitor in non-default project fires on schedule AND early on
     watched failure / Shepherd escalation; Captain role prompt documents `watch` and
     can reach `watch` and all governed recovery tools.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, text

from boss_engine.config import Settings, get_settings
from boss_engine.identity import approval_delegations as ad
from boss_engine.services import (
    agent_wakeups,
    core,
    model_failures,
    self_fix as sf,
    self_fix_build,
    self_fix_install as sfi,
    self_fix_policy as sp,
    self_healing,
    setup_view,
    shepherd_service,
    shepherd_watch,
    subscription_keepalive,
    task_shepherd,
)
from boss_engine.services.budget import BudgetGovernor
from boss_engine.services.jobs import (
    JOB_PRIORITY_BACKGROUND,
    JOB_PRIORITY_INTERACTIVE,
    JOB_PRIORITY_URGENT,
    JobLeaseService,
)
from boss_engine.services.specpack import SpecPackService
from boss_engine.tools import builtin


# --------------------------------------------------------------------------- #
# In-memory SQLite fixture covering the self-healing tables (runs everywhere)
# --------------------------------------------------------------------------- #

def _init_selfheal_schema(conn) -> None:
    stmts = [
        """CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            workspace_id TEXT,
            name TEXT,
            archived_at TIMESTAMP
        )""",
        """CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            priority TEXT,
            risk_tier INTEGER DEFAULT 0
        )""",
        """CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            task_id TEXT,
            kind TEXT NOT NULL,
            payload TEXT DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'queued',
            priority INTEGER NOT NULL DEFAULT 50,
            priority_score INTEGER,
            run_after TIMESTAMP,
            last_error TEXT,
            lease_owner TEXT,
            heartbeat_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE code_task_runs (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            task_id TEXT,
            title TEXT,
            status TEXT NOT NULL,
            phase TEXT DEFAULT 'implement',
            error TEXT,
            pull_request_url TEXT,
            decision_id TEXT,
            spec TEXT DEFAULT '{}',
            state TEXT DEFAULT '{}',
            finalize_ctx TEXT DEFAULT '{}',
            state_version INTEGER DEFAULT 0,
            owner_token TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE github_repository_bindings (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            owner TEXT,
            repo TEXT,
            default_branch TEXT,
            status TEXT DEFAULT 'active',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE shepherd_escalations (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            task_ref TEXT NOT NULL,
            question TEXT NOT NULL,
            options TEXT NOT NULL DEFAULT '[]',
            evidence TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'open',
            answered_by TEXT,
            answer TEXT,
            answered_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE agent_threads (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            actor TEXT NOT NULL,
            surface TEXT NOT NULL DEFAULT 'chat',
            external_ref TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            agent_role TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE agent_messages (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            role TEXT NOT NULL,
            agent_role TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            tool_calls TEXT DEFAULT '[]',
            actions TEXT DEFAULT '[]',
            proposed_actions TEXT DEFAULT '[]',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE agent_wakeups (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            thread_id TEXT,
            actor TEXT NOT NULL,
            prompt TEXT NOT NULL,
            exit_condition TEXT,
            interval_seconds INTEGER,
            at_time TEXT,
            days TEXT DEFAULT '[]',
            timezone TEXT DEFAULT 'UTC',
            next_wake_at TIMESTAMP NOT NULL,
            cycle INTEGER DEFAULT 0,
            max_cycles INTEGER DEFAULT 24,
            deadline_at TIMESTAMP,
            status TEXT DEFAULT 'active',
            last_ran_at TIMESTAMP,
            last_result TEXT,
            consecutive_failures INTEGER DEFAULT 0,
            backoff_max_factor INTEGER DEFAULT 1,
            no_progress_streak INTEGER DEFAULT 0,
            purpose TEXT,
            created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE decisions (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            task_id TEXT,
            question TEXT NOT NULL,
            recommendation TEXT DEFAULT '{}',
            options TEXT DEFAULT '[]',
            risk_tier INTEGER DEFAULT 2,
            cost_summary TEXT DEFAULT '{}',
            deadline_at TIMESTAMP,
            default_action TEXT DEFAULT 'hold',
            status TEXT DEFAULT 'pending',
            approved_by TEXT,
            approved_at TIMESTAMP,
            resolution_note TEXT,
            via_delegate TEXT,
            via_delegation TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE self_fixes (
            id TEXT PRIMARY KEY,
            org_id TEXT,
            project_id TEXT NOT NULL,
            recommendation_id TEXT,
            run_id TEXT,
            step_id TEXT,
            step_kind TEXT,
            signature TEXT NOT NULL,
            class_signature TEXT NOT NULL,
            location TEXT,
            area TEXT DEFAULT 'engine',
            status TEXT NOT NULL,
            refusal TEXT,
            refusal_detail TEXT,
            confidence TEXT DEFAULT 'high',
            confidence_reasons TEXT DEFAULT '[]',
            evidence TEXT DEFAULT '{}',
            diagnosis TEXT DEFAULT '{}',
            base_sha TEXT DEFAULT '',
            fix_commit_sha TEXT,
            fix_tree_sha TEXT,
            branch TEXT,
            tier INTEGER,
            flags TEXT DEFAULT '[]',
            paths TEXT DEFAULT '[]',
            diff_stat TEXT DEFAULT '{}',
            red_green TEXT DEFAULT '{}',
            gates TEXT DEFAULT '{}',
            review TEXT DEFAULT '{}',
            pr TEXT DEFAULT '{}',
            bundle BLOB,
            progress TEXT DEFAULT '{}',
            decision_id TEXT,
            proposal_id TEXT,
            engine TEXT,
            harness TEXT,
            reviewer_engine TEXT,
            budget_reservation_id TEXT,
            budget_usd_micros INTEGER DEFAULT 0,
            cost_micros INTEGER DEFAULT 0,
            repair_rounds INTEGER DEFAULT 0,
            installed_stack_head TEXT,
            installed_at TIMESTAMP,
            resumed_at TIMESTAMP,
            verified_at TIMESTAMP,
            rolled_back_at TIMESTAMP,
            stack_state TEXT DEFAULT 'none',
            started_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE self_fix_tickets (
            id TEXT PRIMARY KEY,
            self_fix_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            body TEXT DEFAULT '{}',
            token TEXT NOT NULL,
            status TEXT DEFAULT 'issued',
            phases TEXT DEFAULT '[]',
            expires_at TIMESTAMP NOT NULL,
            taken_at TIMESTAMP,
            finished_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE self_fix_stack (
            release_ref TEXT NOT NULL,
            position INTEGER NOT NULL,
            self_fix_id TEXT NOT NULL,
            commit_sha TEXT,
            PRIMARY KEY (release_ref, position)
        )""",
        """CREATE TABLE system_state (
            key TEXT PRIMARY KEY,
            value TEXT DEFAULT '{}',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE events (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            actor TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            data TEXT DEFAULT '{}',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE policy_eval_log (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            boundary TEXT NOT NULL,
            action TEXT,
            decision TEXT NOT NULL,
            reason TEXT,
            detail TEXT DEFAULT '{}',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE entitlement_sources (
            project_id TEXT NOT NULL,
            source_id TEXT NOT NULL,
            provider TEXT,
            auth_method TEXT,
            connection_status TEXT DEFAULT 'connected',
            status TEXT DEFAULT 'declared',
            credential_secret_ref_id TEXT,
            cost_mode TEXT DEFAULT 'subscription',
            supported_models TEXT DEFAULT '[]',
            connection_metadata TEXT DEFAULT '{}',
            observed_capacity TEXT DEFAULT '{}',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (project_id, source_id)
        )""",
        """CREATE TABLE budget_policies (
            id TEXT PRIMARY KEY,
            scope_type TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            daily_cap_usd_micros INTEGER DEFAULT 0,
            monthly_cap_usd_micros INTEGER DEFAULT 0,
            burst_cap_usd_micros_per_min INTEGER DEFAULT 0,
            soft_cap_pct REAL DEFAULT 0.7,
            auto_lite_mode_pct REAL DEFAULT 0.85,
            freeze_provisioning_pct REAL DEFAULT 1.0,
            freeze_tier2_pct REAL DEFAULT 0.95,
            operational_intensity TEXT DEFAULT 'balanced',
            version INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE budget_reservations (
            id TEXT PRIMARY KEY,
            allocation_id TEXT,
            project_id TEXT NOT NULL,
            job_id TEXT,
            category TEXT NOT NULL,
            amount_usd_micros INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            reason TEXT,
            expires_at TIMESTAMP NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE cost_receipts (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            reservation_id TEXT,
            receipt_id TEXT,
            category TEXT NOT NULL,
            skill_or_model_id TEXT,
            estimated_usd_micros INTEGER DEFAULT 0,
            actual_usd_micros INTEGER,
            equivalent_usd_micros INTEGER,
            included_in_subscription BOOLEAN DEFAULT 0,
            status TEXT DEFAULT 'actual',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE identity_principals (
            id TEXT PRIMARY KEY,
            org_id TEXT,
            kind TEXT NOT NULL,
            display_name TEXT,
            status TEXT DEFAULT 'active',
            legacy_member_ids TEXT
        )""",
        """CREATE TABLE identity_approval_delegations (
            id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL,
            person_principal_id TEXT NOT NULL,
            delegate_principal_id TEXT NOT NULL,
            credential_id TEXT,
            decision_kinds TEXT NOT NULL,
            project_ids TEXT NOT NULL,
            extra_risk_tiers TEXT DEFAULT '[]',
            daily_cap INTEGER,
            status TEXT DEFAULT 'active',
            purpose TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP NOT NULL,
            revoked_at TIMESTAMP,
            revoked_by TEXT,
            last_used_at TIMESTAMP
        )""",
        """CREATE TABLE identity_approval_delegation_uses (
            delegation_id TEXT NOT NULL,
            decision_id TEXT NOT NULL,
            action TEXT NOT NULL,
            used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
    ]
    for s in stmts:
        conn.execute(text(s))


@pytest.fixture()
def db_engine():
    eng = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(eng, "connect")
    def _register_pg_clock_funcs(dbapi_conn, _record):
        dbapi_conn.create_function("now", 0, lambda: datetime.now(timezone.utc).isoformat())
        dbapi_conn.create_function("clock_timestamp", 0, lambda: datetime.now(timezone.utc).isoformat())

    with eng.begin() as conn:
        _init_selfheal_schema(conn)
        conn.execute(text("INSERT INTO projects (id, name) VALUES ('proj-main', 'Main')"))
        conn.execute(text("INSERT INTO projects (id, name) VALUES ('proj-alpha', 'Alpha')"))
        conn.execute(text(
            "INSERT INTO github_repository_bindings (id, project_id, owner, repo, default_branch, status) "
            "VALUES ('bind_1', 'proj-main', 'acme', 'app', 'main', 'active')"
        ))
    return eng


def _tool_ctx(engine, settings=None, jobs=None):
    st = settings or Settings()

    class _Ctx:
        def __init__(self):
            self.settings = st
            self.jobs = jobs

        @contextmanager
        def begin(self):
            with engine.begin() as c:
                yield c

    return _Ctx()


class _FakeSigner:
    def sign(self, connection, claims):
        return f"signed-jwt.{claims['ticket_id']}"

    def jwks(self, connection):
        return {"keys": []}


# --------------------------------------------------------------------------- #
# Scenario 1: Repo symlink breaks build scan -> Shepherd escalates ->
# Captain wakes -> self-fix requested -> delegated approval (tier <= 2) ->
# installed & verified (waking Captain) -> build retries -> verified close.
# --------------------------------------------------------------------------- #

def test_scenario_1_symlink_breaks_build_shepherd_routes_delegated_self_fix_install_and_verify(
    db_engine, monkeypatch
):
    now = datetime.now(timezone.utc)
    with db_engine.begin() as c:
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, phase, error) "
            "VALUES ('crun_sym1', 'proj-main', 'Build App', 'failed', 'scan', "
            "'OSError: repo symlink loop breaks build scan')"
        ))

        # 1. Shepherd opens an escalation -> automatically routes to Engineering Captain's thread
        #    and creates an immediately-due wakeup monitor.
        esc_id = shepherd_service.open_question(
            c,
            project_id="proj-main",
            task_ref="crun_sym1",
            question="Build crun_sym1 failed during repo scan due to broken symlink.",
            options=["request self-fix", "retry"],
            evidence={"kind": "code_task", "error": "repo symlink breaks build scan"},
        )
        assert esc_id is not None

        esc_row = c.execute(
            text("SELECT evidence FROM shepherd_escalations WHERE id = :id"), {"id": esc_id}
        ).scalar()
        ev = json.loads(esc_row)
        assert ev["routed_to"] == self_healing.ENGINEERING_CAPTAIN
        assert ev["routed_thread_id"]
        assert ev["routed_wakeup_id"]

        # Confirm the Captain thread received the wake message and monitor wakeup is due now.
        msg = c.execute(
            text("SELECT content, agent_role FROM agent_messages WHERE thread_id = :t"),
            {"t": ev["routed_thread_id"]},
        ).mappings().first()
        assert msg is not None and esc_id in msg["content"] and "crun_sym1" in msg["content"]
        assert msg["agent_role"] == self_healing.ENGINEERING_CAPTAIN

        wake = c.execute(
            text("SELECT actor, status, next_wake_at FROM agent_wakeups WHERE id = :id"),
            {"id": ev["routed_wakeup_id"]},
        ).mappings().first()
        assert wake["actor"] == self_healing.ENGINEERING_CAPTAIN
        assert wake["status"] == "active"

        # 2. Check routing for deploys -> Deployment Manager, and generic -> creator.
        assert self_healing.owner_for_escalation(
            c, "proj-main", "dep_123", {"reason": "deploy_failed"}
        ) == self_healing.DEPLOYMENT_MANAGER
        assert self_healing.owner_for_escalation(
            c, "proj-main", "item_999", {"created_by": "alice"}
        ) == "alice"

        # 3. Tier-2 self-fix reaches awaiting_approval; governed delegate approves on behalf of person.
        c.execute(text(
            "INSERT INTO self_fixes (id, project_id, run_id, signature, class_signature, "
            "status, base_sha, fix_commit_sha, fix_tree_sha, branch, tier, pr, decision_id) "
            "VALUES ('sfx_sym1', 'proj-main', 'crun_sym1', 'build:symlink_loop', "
            "'build:symlink_loop', 'awaiting_approval', 'a' || '0', 'b111', 't111', "
            "'boss/self-fix/sfx_sym1', 2, :pr, 'dec_sfx_sym1')"
        ), {"pr": json.dumps({"title": "Ignore broken symlinks during repo scan", "diff": "+skip"})})
        c.execute(text(
            "INSERT INTO decisions (id, project_id, question, recommendation, risk_tier, status) "
            "VALUES ('dec_sfx_sym1', 'proj-main', 'Install BOSS self-fix sfx_sym1?', :rec, 2, 'pending')"
        ), {"rec": json.dumps({
            "action": sfi.ACTION,
            "self_fix_id": "sfx_sym1",
            "card": {"tier": 2, "title": "Ignore broken symlinks during repo scan"},
        })})

        # Verify tier-2 self_fix_install is delegable, while tier-3 / merge-to-main / deploy / spend
        # are HARD-BLOCKED.
        tier2_row = {
            "id": "dec_sfx_sym1",
            "project_id": "proj-main",
            "risk_tier": 2,
            "recommendation": {
                "action": sfi.ACTION,
                "self_fix_id": "sfx_sym1",
                "card": {"tier": 2},
            },
        }
        assert "self_fix_install" in ad.DELEGABLE_KINDS
        assert ad.kind_for(tier2_row) == "self_fix_install"
        assert ad.hard_limit(c, tier2_row) is None

        # Hard-blocks still enforced:
        assert ad.hard_limit(c, {
            "project_id": "proj-main", "risk_tier": 3,
            "recommendation": {"action": sfi.ACTION, "card": {"tier": 3}},
        })[0] == "governance_never_delegated"
        assert ad.hard_limit(c, {
            "project_id": "proj-main", "risk_tier": 2,
            "recommendation": {"action": "review_pull_request", "pr_base": "main"},
        })[0] == "main_merge_never_delegated"
        assert ad.hard_limit(c, {
            "project_id": "proj-main", "risk_tier": 2,
            "recommendation": {"action": "deploy_stack", "environment": "production"},
        })[0] == "deploy_never_delegated"
        assert ad.hard_limit(c, {
            "project_id": "proj-main", "risk_tier": 2,
            "recommendation": {"action": "update_pace_or_daily_cap", "daily_cap_usd_micros": 50_000_000},
        })[0] == "budget_never_delegated"

        # Delegated approval object carries `delegate-of-person` provenance.
        delegated = ad.DelegatedApproval(
            delegation_id="apd_1",
            person_principal_id="usr_ceo",
            person_actor="ceo",
            delegate_principal_id="sa_captain",
            kind="self_fix_install",
            person_name="CEO",
            delegate_name="Engineering Captain",
        )
        assert delegated.provenance == "delegate-of-person"

        # 4. Approved self-fix issues ticket + surfaces clear "Install now" action.
        monkeypatch.setattr(sf, "running_stack_head", lambda: "a0")
        prev_signer = sfi.use_signer(_FakeSigner())
        try:
            # Avoid Postgres-only array/jsonb casts in SQLite for revoke_tickets & report:
            monkeypatch.setattr(sfi, "revoke_tickets", lambda *a, **k: 0)
            monkeypatch.setattr(sf, "emit", lambda *a, **k: None)
            monkeypatch.setattr(sf, "audit", lambda *a, **k: None)
            monkeypatch.setattr(sf, "say", lambda *a, **k: None)
            monkeypatch.setattr(sf, "transition", lambda conn, sid, to, **kw: (
                conn.execute(text("UPDATE self_fixes SET status = :s WHERE id = :i"),
                             {"s": to, "i": sid}),
                sf.get(conn, sid),
            )[1])

            # Insert ticket cleanly via SQLite-safe patch of issue_ticket
            def _sqlite_issue_ticket(conn, settings, sfx_id, *, kind, approved_by=None, trigger="", decision_id=None):
                tid = "sft_sym1"
                conn.execute(text(
                    "INSERT INTO self_fix_tickets (id, self_fix_id, kind, body, token, status, expires_at) "
                    "VALUES (:i, :f, :k, '{}', 'tok', 'issued', :e)"
                ), {"i": tid, "f": sfx_id, "k": kind, "e": now + timedelta(hours=1)})
                return {"ticket_id": tid, "kind": kind, "command": f"boss self-fix install {sfx_id}"}

            monkeypatch.setattr(sfi, "issue_ticket", _sqlite_issue_ticket)
            approved_out = sfi.on_approved(c, Settings(), tier2_row, actor="ceo")
            assert approved_out["ticket_id"] == "sft_sym1"
            assert approved_out["install_now"]["label"] == "Install now"
            assert "boss self-fix install sfx_sym1" in approved_out["install_now"]["command"]

            # Push the Captain's monitor into the future, then complete install -> Captain wakes early!
            future = now + timedelta(minutes=30)
            c.execute(text("UPDATE agent_wakeups SET next_wake_at = :f WHERE id = :id"),
                      {"f": future, "id": ev["routed_wakeup_id"]})
            sfi._wake_captain_on_install_complete(
                c, {"id": "sfx_sym1", "project_id": "proj-main", "run_id": "crun_sym1"}, head="b111"
            )
            woken_at = c.execute(
                text("SELECT next_wake_at FROM agent_wakeups WHERE id = :id"),
                {"id": ev["routed_wakeup_id"]},
            ).scalar()
            assert str(woken_at) < str(future)
        finally:
            sfi.use_signer(prev_signer)

        # 5. Verify gate: closing WITHOUT a passing verification check MUST be refused!
        with pytest.raises(self_healing.VerificationRequiredError):
            self_healing.verify_and_close_escalation(
                c,
                project_id="proj-main",
                escalation_id=esc_id,
                actor="engineering_captain",
                verification_check={
                    "check_kind": "rerun_code_task",
                    "target_id": "crun_sym1",
                    "passed": False,
                },
                result_summary="retry still failed",
            )
        # Escalation remains OPEN.
        assert c.execute(
            text("SELECT status FROM shepherd_escalations WHERE id = :id"), {"id": esc_id}
        ).scalar() == "open"

        # Closing for the WRONG entity MUST also be refused!
        with pytest.raises(self_healing.VerificationRequiredError):
            self_healing.verify_and_close_escalation(
                c,
                project_id="proj-main",
                escalation_id=esc_id,
                actor="engineering_captain",
                verification_check={
                    "check_kind": "rerun_code_task",
                    "target_id": "crun_unrelated",
                    "passed": True,
                },
                result_summary="wrong run passed",
            )

        # After re-running the exact failed item (successor linked via for_task_ref) and passing:
        closed = self_healing.verify_and_close_escalation(
            c,
            project_id="proj-main",
            escalation_id=esc_id,
            actor="engineering_captain",
            verification_check={
                "check_kind": "rerun_code_task",
                "target_id": "crun_sym1_retry2",
                "for_task_ref": "crun_sym1",
                "passed": True,
                "detail": "repo scan completed, tests green",
            },
            result_summary="Self-fix sfx_sym1 installed; retried crun_sym1 as crun_sym1_retry2 and build passed.",
        )
        assert closed["ok"] is True
        assert closed["status"] == "answered"
        assert closed["verification"]["passed"] is True

        # Escalation row records verified result AND Captain thread has the verified message.
        row = c.execute(
            text("SELECT status, answer, evidence FROM shepherd_escalations WHERE id = :id"),
            {"id": esc_id},
        ).mappings().first()
        assert row["status"] == "answered" and row["answer"] == "verified_recovered"
        assert json.loads(row["evidence"])["verification"]["target_id"] == "crun_sym1_retry2"
        thread_msgs = [
            r[0] for r in c.execute(
                text("SELECT content FROM agent_messages WHERE thread_id = :t ORDER BY created_at"),
                {"t": ev["routed_thread_id"]},
            ).all()
        ]
        assert any("Verified Recovery" in m and "crun_sym1_retry2" in m for m in thread_msgs)


# --------------------------------------------------------------------------- #
# Scenario 2: Build on never-pushed branch fails 3x identically ->
# "retry is pointless" escalation -> Captain cancels & starts fresh build on
# project repo + default branch (never extending unpushed branch).
# --------------------------------------------------------------------------- #

def test_scenario_2_three_identical_failures_escalates_retry_is_pointless_and_starts_fresh_build(
    db_engine, monkeypatch
):
    # 1. Shepherd blind spot (c): 3x identical deterministic failure -> "retry is pointless".
    snap = shepherd_watch.RunSnapshot(
        run_id="crun_dead3",
        project_id="proj-main",
        status="failed",
        phase="implement",
        title="Build Billing UI",
        minutes_running=8.0,
        minutes_since_update=1.0,
        run_error="fatal: remote ref refs/heads/boss/unpushed-feature not found",
        platform_retries=2,
        identical_failures=3,
    )
    verdict = shepherd_watch.assess(snap)
    assert verdict.action == "escalate"
    assert verdict.autonomous is False
    assert "retry is pointless" in verdict.reason.lower()
    assert verdict.evidence["reason"] == "retry_is_pointless"
    assert verdict.evidence["identical_failures"] == 3

    # 2. Persist escalation -> routes to Engineering Captain.
    with db_engine.begin() as c:
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, phase, error, spec) "
            "VALUES ('crun_dead3', 'proj-main', 'Build Billing UI', 'failed', 'implement', "
            "'fatal: remote ref refs/heads/boss/unpushed-feature not found', :spec)"
        ), {"spec": json.dumps({
            "owner": "acme",
            "repo": "app",
            "base_branch": "boss/unpushed-feature",
            "instructions": "Implement billing dashboard with invoices table",
            "acceptance_criteria": ["Invoices table renders"],
        })})
        esc_id = shepherd_service.escalate_if_deterministic_repeat(
            c,
            project_id="proj-main",
            task_ref="crun_dead3",
            error="fatal: remote ref refs/heads/boss/unpushed-feature not found",
            identical_count=3,
        )
        assert esc_id is not None
        q = c.execute(
            text("SELECT question FROM shepherd_escalations WHERE id = :id"), {"id": esc_id}
        ).scalar()
        assert "retry is pointless" in q.lower()

    # 3. Captain calls `cancel_workflow_run` (verified wired) and `start_fresh_build` on default branch.
    reg = builtin.build_default_registry()
    cancel_spec = reg.get("cancel_workflow_run")
    fresh_spec = reg.get("start_fresh_build")
    assert cancel_spec is not None and fresh_spec is not None

    # Verify cancel_workflow_run delegates to workflows.cancel_run cleanly.
    cancelled_calls = []
    from boss_engine.services import workflows as _workflows

    monkeypatch.setattr(
        _workflows,
        "cancel_run",
        lambda conn, pid, rid, actor, *, reason: (
            cancelled_calls.append((pid, rid, actor, reason)) or {"status": "cancelled"}
        ),
    )
    cancel_res = cancel_spec.handler(
        _tool_ctx(db_engine),
        project_id="proj-main",
        actor="engineering_captain",
        args={"run_id": "wfr_dead3", "reason": "3x identical unpushed branch failure"},
    )
    assert cancel_res["ok"] is True and cancel_res["status"] == "cancelled"
    assert cancelled_calls == [("proj-main", "wfr_dead3", "engineering_captain",
                                "3x identical unpushed branch failure")]

    # Verify start_fresh_build starts on project default branch ('main'), NEVER extends unpushed branch!
    started_specs = []
    fake_cts = SimpleNamespace(
        start_code_task=lambda conn, **kw: (started_specs.append(kw) or "crun_fresh_main")
    )
    monkeypatch.setattr(builtin, "services_module",
                        lambda name: fake_cts if name == "code_task_service" else __import__(
                            f"boss_engine.services.{name}", fromlist=["*"]))
    fresh_res = fresh_spec.handler(
        _tool_ctx(db_engine),
        project_id="proj-main",
        actor="engineering_captain",
        args={"from_run_id": "crun_dead3", "note": "start fresh from main; old branch never pushed"},
    )
    assert fresh_res["ok"] is True
    assert fresh_res["run_id"] == "crun_fresh_main"
    assert fresh_res["base_branch"] == "main"
    assert fresh_res["extends_run_id"] is None
    assert started_specs[0]["base_branch"] == "main"
    assert started_specs[0]["finalize_ctx"]["fresh_build_from"] == "crun_dead3"
    assert "Implement billing dashboard" in started_specs[0]["instructions"]


# --------------------------------------------------------------------------- #
# Scenario 3: P0 task-less self-fix held by orange budget > 10m ->
# starved-work escalation -> Captain raises priority (honoured by jobs.py!)
# OR proposes Pace/daily-cap card; plus budget.py subscription headroom fix!
# --------------------------------------------------------------------------- #

def test_scenario_3_taskless_p0_self_fix_budget_hold_starvation_priority_pace_and_subscription_budget(
    db_engine, monkeypatch
):
    now = datetime.now(timezone.utc)
    fifteen_min_ago = now - timedelta(minutes=15)
    in_five_min = now + timedelta(minutes=5)

    with db_engine.begin() as c:
        # Task-less self-fix job queued for 15 min under orange budget_hold.
        c.execute(text(
            "INSERT INTO jobs (id, project_id, task_id, kind, payload, status, priority, "
            "run_after, last_error, created_at, updated_at) "
            "VALUES ('job_sfx_p0', 'proj-main', NULL, 'self_fix.build', :pl, 'queued', 60, "
            ":ra, :err, :ca, :ca)"
        ), {
            "pl": json.dumps({"self_fix_id": "sfx_p0_fix"}),
            "ra": in_five_min,
            "err": json.dumps({"message": "held — the budget is orange (orange_defers_non_critical_work)"}),
            "ca": fifteen_min_ago,
        })

        # 1. Shepherd blind spot (b): job queued under budget_hold > 10m escalates as starved work!
        escalated = shepherd_service.escalate_budget_held_jobs(c, "proj-main", min_minutes=10)
        assert len(escalated) == 1
        assert escalated[0]["job_id"] == "job_sfx_p0"
        assert escalated[0]["task_ref"] == "sfx_p0_fix"
        esc_id = escalated[0]["escalation_id"]
        esc_ev = json.loads(c.execute(
            text("SELECT evidence FROM shepherd_escalations WHERE id = :id"), {"id": esc_id}
        ).scalar())
        assert esc_ev["reason"] == "budget_hold_starved"
        assert esc_ev["routed_to"] == self_healing.ENGINEERING_CAPTAIN

    # 2. Before priority raise, jobs.py orange_defers_non_critical_work defers priority=60 job.
    lease_svc = JobLeaseService(Settings())
    orange_snapshot = {
        "budget_state": "orange",
        "utilization_ratio": 0.90,
        "cap_usd_micros": 10_000_000,
        "committed_usd_micros": 9_000_000,
        "period": "day",
        "whose": "today's",
        "cap_name": "daily cap",
        "resets_at": None,
        "resets_at_label": "00:00 UTC",
    }
    monkeypatch.setattr(lease_svc.budget, "status_for_project", lambda *a, **k: orange_snapshot)

    with db_engine.begin() as c:
        deferred = lease_svc._budget_state_policy_for_job(
            c, "proj-main", None, "job_sfx_p0", "self_fix.build"
        )
        assert deferred is not None and deferred["reason"] == "orange_defers_non_critical_work"

    # 3. Captain raises the job's priority to 'urgent' (P0) via set_job_priority ->
    #    run_after is cleared AND jobs.py now HONOURS the job's own priority (returns None = runs!).
    reg = builtin.build_default_registry()
    prio_res = reg.get("set_job_priority").handler(
        _tool_ctx(db_engine),
        project_id="proj-main",
        actor="engineering_captain",
        args={"job_id": "job_sfx_p0", "band": "urgent", "reason": "P0 self-fix unblocks all builds"},
    )
    assert prio_res["ok"] is True and prio_res["priority"] == JOB_PRIORITY_URGENT

    with db_engine.begin() as c:
        admitted_in_orange = lease_svc._budget_state_policy_for_job(
            c, "proj-main", None, "job_sfx_p0", "self_fix.build"
        )
        assert admitted_in_orange is None, "task-less P0 self-fix MUST run in orange budget"

        # Even in RED budget, a P0 job is NOT halted by red_halts_non_p0_work!
        red_snapshot = {**orange_snapshot, "budget_state": "red", "utilization_ratio": 1.0}
        monkeypatch.setattr(lease_svc.budget, "status_for_project", lambda *a, **k: red_snapshot)
        admitted_in_red = lease_svc._budget_state_policy_for_job(
            c, "proj-main", None, "job_sfx_p0", "self_fix.build"
        )
        assert admitted_in_red is None, "task-less P0 self-fix MUST NOT be halted by red_halts_non_p0_work"

    # 4. Captain can also propose a Pace / daily-cap limit change as a one-click decision card!
    pace_res = reg.get("propose_pace_change").handler(
        _tool_ctx(db_engine),
        project_id="proj-main",
        actor="engineering_captain",
        args={
            "daily_cap_usd": 25.0,
            "operational_intensity": "aggressive",
            "reason": "Orange budget held P0 self-fix for 15 minutes",
        },
    )
    assert pace_res["ok"] is True and pace_res["decision_id"]
    with db_engine.begin() as c:
        dec = c.execute(
            text("SELECT question, recommendation, status FROM decisions WHERE id = :id"),
            {"id": pace_res["decision_id"]},
        ).mappings().first()
        rec = json.loads(dec["recommendation"])
        assert dec["status"] == "pending"
        assert rec["action"] == "update_pace_or_daily_cap"
        assert rec["daily_cap_usd_micros"] == 25_000_000
        assert rec["operational_intensity"] == "aggressive"

    # 5. Critical Fix #1 (budget.py): included_in_subscription=True NEVER counts against a money
    #    cap and reservations for subscription runs NEVER hold money headroom!
    gov = BudgetGovernor(Settings())
    fake_status = {
        "budget_state": "green",
        "cap_usd_micros": 10_000_000,
        "reserved_usd_micros": 0,
        "actual_usd_micros": 0,
        "available_usd_micros": 10_000_000,
        "committed_usd_micros": 0,
    }
    monkeypatch.setattr(gov, "status_for_project", lambda *a, **k: fake_status)
    with db_engine.begin() as c:
        q = gov.quote(
            c, "proj-main", "model", 25_000_000, "claude subscription build",
            included_in_subscription=True,
        )
        assert q["allowed"] is True
        assert q["requested_usd_micros"] == 0
        assert q["equivalent_usd_micros"] == 25_000_000
        assert q["post_reservation_available_usd_micros"] == 10_000_000

        res = gov.reserve(
            c, "proj-main", "model", 25_000_000, "claude subscription build", 60,
            included_in_subscription=True,
        )
        assert res["status"] == "reserved"
        assert res["included_in_subscription"] is True
        assert res["amount_usd_micros"] == 0
        stored_amt = c.execute(
            text("SELECT amount_usd_micros FROM budget_reservations WHERE id = :id"),
            {"id": res["reservation_id"]},
        ).scalar()
        assert int(stored_amt) == 0, "subscription reservation must hold $0 money headroom"


# --------------------------------------------------------------------------- #
# Scenario 4: Sandbox can't log in to Claude ("fix:" hint) -> escalated ->
# protected-path self-fix prepares tier-3 PR instead of refusing.
# --------------------------------------------------------------------------- #

def test_scenario_4_sandbox_login_fix_hint_escalates_and_protected_self_fix_prepares_tier3_pr(
    db_engine,
):
    err = (
        "BOSS could not run claude_code: Not logged in inside sandbox; "
        "fix: run `boss connect claude` and check sandbox credential mount."
    )

    # 1. Shepherd blind spot (a): error carrying "fix:" hint STILL escalates (never retries).
    snap = shepherd_watch.RunSnapshot(
        run_id="crun_sbx1",
        project_id="proj-main",
        status="failed",
        phase="implement",
        title="Build Payments",
        minutes_running=2.0,
        minutes_since_update=0.5,
        run_error=err,
        platform_retries=0,
    )
    verdict = shepherd_watch.assess(snap)
    assert verdict.action == "escalate"
    assert verdict.autonomous is False
    assert verdict.evidence["blocks_all_builds"] is True
    assert verdict.evidence["has_fix_hint"] is True
    assert task_shepherd.classify(err) == task_shepherd.HARNESS_BLOCKED
    assert task_shepherd.HARNESS_BLOCKED not in shepherd_service.AUTONOMOUS_CLASSES

    # 2. Protected-path self-fix (sandbox boundary!) prepares patch + tests as a tier-3 PR
    #    for a person to approve instead of refusing.
    with db_engine.begin() as c:
        esc_id = shepherd_service.open_question(
            c,
            project_id="proj-main",
            task_ref="crun_sbx1",
            question=f"Build blocked by sandbox login error: {err}",
            options=["prepare tier-3 self-fix PR", "reconnect claude"],
            evidence={"kind": "code_task", "reason": "harness_blocked", "has_fix_hint": True},
        )
        assert esc_id is not None

        c.execute(text(
            "INSERT INTO self_fixes (id, project_id, run_id, signature, class_signature, "
            "status, base_sha) VALUES ('sfx_sbx1', 'proj-main', 'crun_sbx1', "
            "'build:sandbox_claude_login', 'build:sandbox_claude_login', 'fixing', 'abc123')"
        ))

        protected_change = sp.FileChange(
            path="engine/boss_engine/services/sandbox_identity.py",
            status="M",
            before="def mount_claude_env():\n    return {}\n",
            after="def mount_claude_env():\n    return {'CLAUDE_PROXY_READY': '1'}\n",
        )
        # Confirm this path really IS a protected (`never`) path in self_fix_paths.yaml!
        raw_verdict = sp.classify([protected_change])
        assert not raw_verdict.ok and raw_verdict.never

        # Prepare tier-3 PR instead of refusing:
        prepared = self_fix_build.prepare_protected_path_pr(
            c,
            Settings(),
            sfx_id="sfx_sbx1",
            diagnosis={
                "hypothesis": "Sandbox credential proxy env var was missing for Claude login.",
                "location": {"file": "engine/boss_engine/services/sandbox_identity.py",
                             "function": "mount_claude_env"},
            },
            changes=[protected_change],
            tests={
                "engine/tests/test_sandbox_claude_login.py": "def test_mount(): assert True\n",
            },
            diff="--- a/engine/boss_engine/services/sandbox_identity.py\n+++ b/engine/boss_engine/services/sandbox_identity.py\n",
            title="Propagate Claude proxy readiness into sandbox boundary",
        )
        assert prepared["ok"] is True
        assert prepared["status"] == sf.AWAITING_APPROVAL
        assert prepared["tier"] == 3
        assert prepared["delivery"] == "tier3_pr"
        assert prepared["protected_path_pr"] is True
        assert "engine/boss_engine/services/sandbox_identity.py" in prepared["protected_paths"]
        assert "engine/tests/test_sandbox_claude_login.py" in prepared["tests"]

        # Verify the created decision is tier-3, person-only, and HARD-BLOCKED from delegate approval!
        dec = c.execute(
            text("SELECT risk_tier, recommendation, status FROM decisions WHERE id = :id"),
            {"id": prepared["decision_id"]},
        ).mappings().first()
        rec = json.loads(dec["recommendation"])
        assert dec["risk_tier"] == 3 and dec["status"] == "pending"
        assert rec["action"] == "self_fix.review_protected_pr"
        assert rec["protected_path_pr"] is True
        assert rec["requires_person_approval"] is True
        limit = ad.hard_limit(c, {
            "id": prepared["decision_id"],
            "project_id": "proj-main",
            "risk_tier": 3,
            "recommendation": rec,
        })
        assert limit is not None and limit[0] == "governance_never_delegated"


# --------------------------------------------------------------------------- #
# Scenario 5: Model signed out (`loggedIn: false`) -> status goes red within
# one check (never "Working"), operator told ONCE.
# --------------------------------------------------------------------------- #

def test_scenario_5_model_signed_out_goes_red_in_one_check_and_tells_operator_once(
    db_engine, monkeypatch
):
    now = datetime.now(timezone.utc)
    with db_engine.begin() as c:
        # Initially recorded as Working!
        c.execute(text(
            "INSERT INTO entitlement_sources (project_id, source_id, provider, auth_method, "
            "connection_status, status, cost_mode, connection_metadata, observed_capacity) "
            "VALUES ('proj-main', 'anthropic_claude_code', 'claude_code', 'official_cli_oauth', "
            "'connected', 'declared', 'subscription', :meta, :cap)"
        ), {
            "meta": json.dumps({"last_check": {"ok": True, "state": "working", "at": now.isoformat()}}),
            "cap": json.dumps({"credential_state": "ok", "credential_present": True}),
        })

        # Confirm model_failures recognizes {"loggedIn": false}
        signed_out_json = '{"loggedIn": false, "authMethod": "none"}'
        assert model_failures.is_login_rejected(signed_out_json) is True

        # Capture operator decision cards created by _raise_login_card.
        cards_raised = []
        monkeypatch.setattr(
            subscription_keepalive,
            "_raise_login_card",
            lambda conn, pid, sid, prov: cards_raised.append((pid, sid, prov)),
        )

        # FIRST check: CLI auth reports loggedIn: false -> status goes RED immediately & tells operator ONCE.
        first = subscription_keepalive.record_cli_sign_out_check(
            c,
            project_id="proj-main",
            source_id="anthropic_claude_code",
            provider="claude_code",
            output=signed_out_json,
        )
        assert first["signed_out"] is True
        assert first["state"] == "login_expired"
        assert first["tone"] == "red"
        assert first["escalated"] is True
        assert first["escalation_id"] is not None
        assert len(cards_raised) == 1

        # Verify setup_view immediately reflects RED / Login expired (NEVER "Working")!
        row = c.execute(text(
            "SELECT connection_metadata, observed_capacity FROM entitlement_sources "
            "WHERE project_id = 'proj-main' AND source_id = 'anthropic_claude_code'"
        )).mappings().first()
        state, _, _ = setup_view.source_state(
            kind="subscription",
            metadata=json.loads(row["connection_metadata"]),
            capacity=json.loads(row["observed_capacity"]),
            budget_spent=False,
            now=now,
        )
        assert state == "login_expired" and state != "working"

        # Also verify claude_login_state directly converts loggedIn: false -> login_expired (never working)!
        cls_state, _ = setup_view.claude_login_state(
            "working", provider="claude_code", kind="subscription",
            login={"loggedIn": False, "state": "signed_out"},
        )
        assert cls_state == "login_expired"

        # SECOND check while still signed out -> stays red, does NOT spam a second escalation or card!
        second = subscription_keepalive.record_cli_sign_out_check(
            c,
            project_id="proj-main",
            source_id="anthropic_claude_code",
            provider="claude_code",
            output=signed_out_json,
        )
        assert second["signed_out"] is True
        assert second["escalated"] is False
        assert len(cards_raised) == 1
        esc_count = c.execute(
            text("SELECT count(*) FROM shepherd_escalations WHERE task_ref = 'model_auth:anthropic_claude_code'")
        ).scalar()
        assert int(esc_count) == 1, "operator must be told ONCE, not spammed"


# --------------------------------------------------------------------------- #
# Scenario 6: Engineering Captain monitor in non-default project fires on
# schedule AND early on watched failure / Shepherd escalation; Captain prompt
# documents `watch` and can reach all recovery tools.
# --------------------------------------------------------------------------- #

def test_scenario_6_captain_monitor_non_default_project_fires_on_schedule_and_early_on_failure(
    db_engine, monkeypatch
):
    # 1. Worker tick covers EVERY live project (not only default project).
    from apps.worker.boss_worker import main as worker_main

    monkeypatch.setattr(worker_main, "_last_agent_wakeups_monotonic", 0.0)
    fake_client = MagicMock()
    fake_client.tick_agent_wakeups.return_value = {
        "ran": [{"project_id": "proj-alpha", "status": "active", "cycle": 1}]
    }
    fake_settings = SimpleNamespace(default_project_id="boss-dogfood", project_id="boss-dogfood")
    worker_main._tick_agent_wakeups(fake_client, fake_settings)
    fake_client.tick_agent_wakeups.assert_called_once_with("")

    # 2. Engineering Captain role spec explicitly documents `watch` and can reach `watch`
    #    plus every governed recovery tool.
    role = SpecPackService(get_settings()).load_role_spec("engineering_captain")
    must_text = " ".join(role.get("boundaries", {}).get("must") or [])
    assert "watch" in must_text.lower()
    forbidden = set((role.get("permissions") or {}).get("forbidden_skills") or [])
    reg = builtin.build_default_registry()
    for tool_name in (
        "watch",
        "cancel_workflow_run",
        "start_fresh_build",
        "retry_workflow_step",
        "set_job_priority",
        "request_self_fix",
        "propose_pace_change",
        "verify_and_close_escalation",
    ):
        spec = reg.get(tool_name)
        assert spec is not None, f"missing governed recovery tool {tool_name}"
        assert spec.exposure is not None
        assert spec.permission not in forbidden

    # 3. Monitor in NON-DEFAULT project ('proj-alpha') fires on schedule AND wakes EARLY
    #    when a watched code_task fails or Shepherd escalates it!
    now = datetime.now(timezone.utc)
    future_due = now + timedelta(minutes=20)
    with db_engine.begin() as c:
        c.execute(text(
            "INSERT INTO agent_wakeups (id, project_id, kind, thread_id, actor, prompt, "
            "exit_condition, interval_seconds, next_wake_at, max_cycles, status, created_by) "
            "VALUES ('wake_alpha1', 'proj-alpha', 'monitor', 'thr_alpha1', 'engineering_captain', "
            "'Monitor build crun_alpha_99 in proj-alpha', 'crun_alpha_99 completes or recovers', "
            "1200, :nw, 10, 'active', 'engineering_captain')"
        ), {"nw": future_due})

        # Not due yet before the watched failure:
        nwa_before = c.execute(
            text("SELECT next_wake_at FROM agent_wakeups WHERE id = 'wake_alpha1'")
        ).scalar()
        assert str(nwa_before) >= str(future_due)[:19]

        # Watched entity fails -> emit_event triggers early wakeup hook!
        # Use direct hook (which emit_event invokes) on SQLite connection:
        core._wakeup_event_hook(
            c,
            "proj-alpha",
            "code_task.failed",
            "code_task_run",
            "crun_alpha_99",
            {"run_id": "crun_alpha_99", "error": "build failed"},
        )

        nwa_after = c.execute(
            text("SELECT next_wake_at FROM agent_wakeups WHERE id = 'wake_alpha1'")
        ).scalar()
        assert str(nwa_after) < str(future_due), "monitor in non-default project must wake early on watched failure"

        # Verify wakeup.woken_early event was logged:
        ev_row = c.execute(
            text("SELECT event_type, entity_id, data FROM events "
                 "WHERE project_id = 'proj-alpha' AND event_type = 'wakeup.woken_early'")
        ).mappings().first()
        assert ev_row is not None and ev_row["entity_id"] == "wake_alpha1"
        assert json.loads(ev_row["data"])["watched_entity_id"] == "crun_alpha_99"
