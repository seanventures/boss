"""THE START PATH OF A BUILD, MEASURED (BOSSAPP-1513).

WHY. "Starting steps is slow": on the laptop's recorded runs a build took 7.8 s p50 / 19 s p90 from
its job's lease to its first agent prompt, a session took 5.5 s from its prompt to its first event
(~3 s of it the CLI starting), and one stage handed to the next in 1.9 s p50 / 39 s p90. None of
that could be broken down: there was no workspace-ready, sandbox-ready or process-started time
anywhere, and agent_turns rows of a non-streaming engine are written at the end of the session.

WHAT IT RECORDS, per attempt (in this process, bounded, dropped when the attempt ends):

  * the build's points, each once, as seconds since the attempt was claimed:
    `claimed` (the job's lease, else the attempt's entry) -> `entered` -> `workspace_ready`
    (the checkout exists) -> `sandbox_ready` (commands can run in it) -> `first_prompt`
    (the first engine session is asked) -> `engine_started` (its process is up) -> `first_event`
    (the engine's first turn);
  * every engine session: its stage, when it was asked, when its process started, its first
    event, its end, whether it continued an earlier session, and the gap from the session before
    it ended (stage -> stage);
  * `prep` marks between `entered` and `first_prompt`, so a slow step in preparation is named.

At the end of the attempt the profile is written to `code_task_runs.state.start_profile` and as
one `code_task.start_profile` event (the attempt's row; the latency budget script reads either).
A failure here never fails a build: every entry point swallows its own errors.

The clocks are monotonic; one wall-clock anchor (`claimed_at`) places them.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

log = logging.getLogger(__name__)

#: The build's own points, in the order they happen.
POINTS = ("claimed", "entered", "workspace_ready", "sandbox_ready", "first_prompt",
          "engine_started", "first_event")
#: At most this many attempts are profiled at once in one process (a build runs on one thread
#: of the API; anything past this is an attempt that never ended, and is dropped oldest first).
_CAP = 32
#: Sessions and prep marks kept per attempt (a long build has dozens of sessions; the first and
#: the stage boundaries are what is read).
_SESSIONS_CAP = 80
_PREP_CAP = 40


@dataclass
class _Session:
    stage: str
    read_only: bool
    asked: float
    resumed: bool = False
    engine_started: Optional[float] = None
    first_event: Optional[float] = None
    ended: Optional[float] = None
    gap: Optional[float] = None
    #: Of the gap: seconds in sandbox commands (gates, installs) and waiting for the heavy slot.
    gap_work: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        def r(v: Optional[float]) -> Optional[float]:
            return None if v is None else round(v, 3)

        return {"stage": self.stage, "read_only": self.read_only, "resumed": self.resumed,
                "asked": r(self.asked),
                "to_engine_started": r(None if self.engine_started is None
                                       else self.engine_started - self.asked),
                "to_first_event": r(None if self.first_event is None
                                    else self.first_event - self.asked),
                "seconds": r(None if self.ended is None else self.ended - self.asked),
                "gap_from_previous": r(self.gap),
                **{f"gap_{k}": r(v) for k, v in self.gap_work.items()}}


@dataclass
class _Profile:
    run_id: str
    t0: float
    claimed_at: datetime
    points: dict[str, float] = field(default_factory=dict)
    prep: list[tuple[str, float]] = field(default_factory=list)
    sessions: list[_Session] = field(default_factory=list)
    reuse: dict[str, Any] = field(default_factory=dict)
    #: Work since the last session ended, handed to the next session's gap.
    pending: dict[str, float] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


_RUNS: "dict[str, _Profile]" = {}
_LOCK = threading.Lock()
#: The session each thread has open: review seats run on threads of one build.
_OPEN = threading.local()


def _now() -> float:
    return time.monotonic()


def _run_id_now() -> Optional[str]:
    try:
        from .llm_telemetry import get_llm_context

        rid = get_llm_context().get("run_id")
    except Exception:  # noqa: BLE001
        return None
    return str(rid) if rid else None


def _profile(run_id: Optional[str]) -> Optional[_Profile]:
    rid = run_id or _run_id_now()
    if not rid:
        return None
    with _LOCK:
        return _RUNS.get(str(rid))


def begin(run_id: str, *, leased_at: Optional[datetime] = None) -> None:
    """The attempt starts here. `leased_at` (the job's lease) back-dates `claimed`, so the
    hop from the worker's claim to this process is part of the start path, as it is for a
    person waiting."""
    try:
        now = _now()
        wall = datetime.now(timezone.utc)
        back = 0.0
        if leased_at is not None:
            if leased_at.tzinfo is None:
                leased_at = leased_at.replace(tzinfo=timezone.utc)
            back = max(0.0, min((wall - leased_at).total_seconds(), 600.0))
        prof = _Profile(run_id=str(run_id), t0=now - back, claimed_at=wall)
        prof.points["claimed"] = 0.0
        prof.points["entered"] = back
        with _LOCK:
            _RUNS[str(run_id)] = prof
            while len(_RUNS) > _CAP:
                _RUNS.pop(next(iter(_RUNS)))
    except Exception:  # noqa: BLE001
        log.debug("start profile not begun for %s", run_id, exc_info=True)


def mark(point: str, run_id: Optional[str] = None) -> None:
    """A build point (POINTS), recorded the first time only; anything else is a `prep` mark."""
    prof = _profile(run_id)
    if prof is None:
        return
    at = _now() - prof.t0
    with prof.lock:
        if point in POINTS:
            prof.points.setdefault(point, at)
        elif "first_prompt" not in prof.points and len(prof.prep) < _PREP_CAP:
            prof.prep.append((point, at))


def note_reuse(key: str, value: Any, run_id: Optional[str] = None) -> None:
    """What this attempt reused instead of preparing again (a warm workspace, a session)."""
    prof = _profile(run_id)
    if prof is None:
        return
    with prof.lock:
        if key == "sessions_continued":
            prof.reuse[key] = int(prof.reuse.get(key) or 0) + int(value or 0)
        else:
            prof.reuse[key] = value


def spent(kind: str, seconds: float, run_id: Optional[str] = None) -> None:
    """Time between sessions that is work, not start overhead: `commands` (a sandbox command)
    or `slot_wait` (waiting for the heavy-build slot)."""
    prof = _profile(run_id)
    if prof is None:
        return
    with prof.lock:
        prof.pending[kind] = prof.pending.get(kind, 0.0) + max(0.0, float(seconds))


def session_asked(*, stage: Optional[str], read_only: bool, resumed: bool) -> Optional[tuple]:
    """An engine session of the current run is asked (ContractedAgent.run_role, every engine).
    Returns the session's handle (for `first_event` / `session_ended`), or None."""
    prof = _profile(None)
    _OPEN.session = None
    if prof is None:
        return None
    at = _now() - prof.t0
    with prof.lock:
        prof.points.setdefault("first_prompt", at)
        last_end = max((s.ended for s in prof.sessions if s.ended is not None), default=None)
        sess = _Session(stage=str(stage or ""), read_only=bool(read_only), asked=at,
                        resumed=bool(resumed),
                        gap=None if last_end is None else max(0.0, at - last_end),
                        gap_work=dict(prof.pending) if last_end is not None else {})
        prof.pending = {}
        if len(prof.sessions) < _SESSIONS_CAP:
            prof.sessions.append(sess)
    _OPEN.session = (prof, sess)
    return _OPEN.session


def engine_started() -> None:
    """The engine's process is up: called by a driver right after it spawns, on the thread that
    asked for the session; a second call in the same session is ignored."""
    held = getattr(_OPEN, "session", None)
    if not held:
        return
    prof, sess = held
    at = _now() - prof.t0
    with prof.lock:
        if sess.engine_started is None:
            sess.engine_started = at
        prof.points.setdefault("engine_started", at)


def first_event(handle: Optional[tuple]) -> None:
    """The engine's first turn (a streamed event, else its result). Any thread."""
    if not handle:
        return
    prof, sess = handle
    at = _now() - prof.t0
    with prof.lock:
        if sess.first_event is not None:
            return
        if sess.engine_started is None:
            # An engine that reports no process start (in-process, scripted): it was up when it
            # answered.
            sess.engine_started = at
            prof.points.setdefault("engine_started", at)
        sess.first_event = at
        prof.points.setdefault("first_event", at)


def session_ended(handle: Optional[tuple]) -> None:
    if getattr(_OPEN, "session", None) is handle:
        _OPEN.session = None
    if not handle:
        return
    first_event(handle)  # a session that streamed nothing answered with its result
    prof, sess = handle
    with prof.lock:
        sess.ended = _now() - prof.t0


def session_resumed(handle: Optional[tuple], resumed: bool) -> None:
    """What the session actually did, once the engine answered: continued the earlier one
    (natively, or seeded with it), or started fresh — whatever it was asked."""
    if not handle:
        return
    prof, sess = handle
    with prof.lock:
        sess.resumed = bool(resumed)


def summary(run_id: str) -> Optional[dict[str, Any]]:
    prof = _profile(run_id)
    if prof is None:
        return None
    with prof.lock:
        pts = {k: round(v, 3) for k, v in prof.points.items()}
        sessions = [s.as_dict() for s in prof.sessions]
        prep = [{"step": k, "at": round(v, 3)} for k, v in prof.prep]
        reuse = dict(prof.reuse)

    def span(a: str, b: str) -> Optional[float]:
        return round(pts[b] - pts[a], 3) if a in pts and b in pts else None

    gaps = sorted(s["gap_from_previous"] for s in sessions if s["gap_from_previous"] is not None)
    # The gap less the work done in it (gates, installs, the slot wait): what a stage boundary
    # itself costs.
    overhead = sorted(max(0.0, s["gap_from_previous"] - (s.get("gap_commands") or 0.0)
                          - (s.get("gap_slot_wait") or 0.0))
                      for s in sessions if s["gap_from_previous"] is not None)
    ttfe = sorted(s["to_first_event"] for s in sessions if s["to_first_event"] is not None)
    return {
        "claimed_at": prof.claimed_at.isoformat(),
        "points": pts,
        "claimed_to_first_prompt": span("claimed", "first_prompt"),
        "breakdown": {"claim_to_entry": span("claimed", "entered"),
                      "workspace": span("entered", "workspace_ready"),
                      "sandbox": span("workspace_ready", "sandbox_ready"),
                      "prompt_build": span("sandbox_ready", "first_prompt"),
                      "engine_start": span("first_prompt", "engine_started"),
                      "first_event": span("engine_started", "first_event")},
        "risk_wait": _prep_span(prep, "sandbox_ready", "risk_tier_ready", pts),
        "sessions": sessions,
        "session_to_first_event_p50": _pct(ttfe, 0.5),
        "stage_gap_p50": _pct(gaps, 0.5),
        "stage_gap_p90": _pct(gaps, 0.9),
        "stage_overhead_p50": _pct(overhead, 0.5),
        "stage_overhead_p90": _pct(overhead, 0.9),
        "prep": prep,
        "reuse": reuse,
    }


def _prep_span(prep: list[dict], a: str, b: str, pts: dict) -> Optional[float]:
    at = {p["step"]: p["at"] for p in prep}
    at.update(pts)
    return round(at[b] - at[a], 3) if a in at and b in at else None


def _pct(values: list[float], q: float) -> Optional[float]:
    if not values:
        return None
    i = min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))
    return round(values[i], 3)


def finish(engine: Any, run_id: str, project_id: Optional[str], *,
           fencing_token: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Write the profile on the attempt and forget it. Never raises. FENCED (run_fencing): an
    execution that no longer owns the run (a zombie after a reclaim) writes nothing, so it can
    never overwrite the profile of the attempt that replaced it."""
    data = None
    try:
        data = summary(run_id)
        if data is not None and engine is not None:
            import json

            from .core import emit_event
            from .run_fencing import RunFenced, guarded_update, hash_token

            with engine.begin() as c:
                try:
                    guarded_update(
                        c, run_id, hash_token(fencing_token),
                        "state = COALESCE(state, '{}'::jsonb) "
                        "|| jsonb_build_object('start_profile', CAST(:p AS JSONB))",
                        {"p": json.dumps(data, default=str)}, where="start_profile")
                except RunFenced:
                    return data
                if project_id:
                    emit_event(c, project_id, "code_task.start_profile", "boss",
                               "code_task_run", run_id, data)
    except Exception:  # noqa: BLE001 — measuring never fails a build
        log.warning("start profile not written for %s", run_id, exc_info=True)
    finally:
        with _LOCK:
            _RUNS.pop(str(run_id), None)
    return data


__all__ = ["POINTS", "begin", "engine_started", "finish", "first_event", "mark", "note_reuse",
           "session_asked", "session_ended", "session_resumed", "spent", "summary"]
