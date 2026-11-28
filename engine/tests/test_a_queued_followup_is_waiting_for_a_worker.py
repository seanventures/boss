"""A follow-up can have run status running before any worker has claimed its job."""
from datetime import datetime, timezone

from boss_engine.services.project_experience.work import attempt_state


def test_work_stats_distinguish_a_queued_followup_from_a_claimed_one():
    now = datetime.now(timezone.utc)
    attempt = {"status": "running", "phase": "queued", "live_job": True, "updated_at": now}
    assert attempt_state({**attempt, "waiting_for_worker": True}, now, 900) == ("planned", None)
    assert attempt_state({**attempt, "waiting_for_worker": False}, now, 900) == ("running", None)
    assert attempt_state({**attempt, "waiting_for_worker": True, "merge_open": True}, now, 900) == ("needs_you", None)
