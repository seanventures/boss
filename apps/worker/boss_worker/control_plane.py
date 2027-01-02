from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import httpx


@dataclass
class LeasedJob:
    id: str
    project_id: str
    task_id: Optional[str]
    kind: str
    payload: dict[str, Any]
    attempt: int
    max_attempts: int
    lease_token: str
    lease_expires_at: str
    data_boundary: str = "internal"
    work_item_id: Optional[str] = None
    tracker_binding_id: Optional[str] = None
    allocation_id: Optional[str] = None
    priority_score: Optional[float] = None
    workload_class: str = "general"
    resource_units: int = 1
    #: Fencing epoch (BOSSAPP-986): the lease's monotonically increasing ownership number.
    fence_epoch: int = 0


class StepCrashed(RuntimeError):
    """The control plane crashed running a step: carries its status and what it said."""

    def __init__(self, status: int, detail: str):
        super().__init__(f"The control plane crashed running this step (HTTP {status}): {detail}"
                         if detail else f"The control plane crashed running this step (HTTP {status})")
        self.status = status
        self.detail = detail


def _detail_of(response: Any) -> str:
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 — a plain-text error page
        return (response.text or "").strip()[:300]
    if isinstance(body, dict):
        return str(body.get("detail") or body.get("error") or "")[:300]
    return str(body)[:300]


def worker_memory(worker_id: str) -> Optional[dict[str, Any]]:
    """This container's memory for light admission (BOSSAPP-1512): its cgroup cap and what it
    holds that the kernel cannot take back; None without a cap (it shares the machine)."""
    import re

    try:
        from boss_engine.services.self_observability import memory_snapshot

        snap = memory_snapshot()
    except Exception:  # noqa: BLE001 — a poll never fails for want of this
        return None
    if not snap.get("limit_mb"):
        return None
    return {"worker": re.sub(r"-s\d+$", "", str(worker_id or "")),
            "limit_mb": snap.get("limit_mb"), "used_mb": snap.get("used_mb"),
            "unreclaimable_mb": snap.get("unreclaimable_mb")}


class _RotatingBearerAuth(httpx.Auth):
    """Attach a freshly minted/rotated worker bearer token to every outgoing request (BOSSAPP-1536)."""

    def __init__(self, credential_provider: Any) -> None:
        self._provider = credential_provider

    def auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {self._provider.token()}"
        yield request


def _rejoin_headers(rejoin: bool) -> Optional[dict[str, str]]:
    """X-Boss-Rejoin: the API only JOINS the job's live build (or returns its answer), never
    starts one (apps/api/app/hosted_jobs.py)."""
    return {"X-Boss-Rejoin": "1"} if rejoin else None


class ControlPlaneClient:
    def __init__(
        self,
        base_url: str,
        timeout: float = 30.0,
        api_key: Optional[str] = None,
        credential_provider: Optional[Any] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.worker_id: Optional[str] = None
        self.credential_provider = credential_provider
        #: Did the last poll's API hold the request (wait_ms honoured)? False on an older API.
        self.long_polled: bool = False
        # Lease-control requests must not inherit the two-hour execution read timeout.
        # httpx bounds each network phase; long execution calls retain their own timeout.
        self.lease_timeout_seconds = max(0.1, min(float(timeout), 30.0))
        self._lease_timeout = httpx.Timeout(self.lease_timeout_seconds)
        headers = {"Accept": "application/json"}
        auth: Optional[httpx.Auth] = None
        if credential_provider is not None:
            auth = _RotatingBearerAuth(credential_provider)
        elif api_key and api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"
        # Long-running jobs (software-factory PR proposals run the model + create a
        # GitHub PR + poll CI) can take a few minutes server-side. Keep connect short
        # but allow a generous read timeout so the worker doesn't abandon the call.
        # read must exceed the LONGEST single control-plane call. A code.task runs the WHOLE
        # governed pipeline (design → tests → implement → review → mutation → PR) in ONE
        # request — many stages, each up to code_agent_timeout. 3600s was still shorter
        # than a real BugBox run (verify-green then opening_pr died as "timed out").
        # The lease heartbeat keeps the lease alive; this keeps the HTTP call alive too.
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(connect=10.0, read=7200.0, write=30.0, pool=30.0),
            headers=headers,
            auth=auth,
        )

    def auth_headers(self) -> dict[str, str]:
        if self.credential_provider is not None:
            return self.credential_provider.headers()
        auth = self._client.headers.get("Authorization")
        return {"Authorization": auth} if auth else {}

    def close(self) -> None:
        self._client.close()

    def poll(
        self,
        worker_id: str,
        capabilities: list[str],
        lease_ttl_seconds: int,
        wait_ms: int = 0,
    ) -> Optional[LeasedJob]:
        """One claim. `wait_ms` > 0 asks the API to hold the request until a job appears
        (P9a-5): the answer says whether it did (`self.long_polled`), so an idle answer from an
        API that ignored it (version skew) still gets the poll-interval sleep."""
        self.worker_id = worker_id
        body: dict[str, Any] = {
            "worker_id": worker_id,
            "capabilities": capabilities,
            "lease_ttl_seconds": lease_ttl_seconds,
        }
        if wait_ms and wait_ms > 0:
            body["wait_ms"] = int(wait_ms)
        memory = worker_memory(worker_id)
        if memory:
            # Light agents run in THIS container: the API admits them against its room.
            body["memory"] = memory
        # Only a poll that answers can say the API held it. A refused or failed poll must not
        # inherit the last success's flag: the idle loop would skip its sleep and retry at once
        # (16,000 traces in two minutes while the API restarted).
        self.long_polled = False
        response = self._client.post(
            "/v1/worker/poll", json=body,
            timeout=httpx.Timeout(connect=10.0, read=max(30.0, wait_ms / 1000.0 + 15.0),
                                  write=30.0, pool=30.0),
        )
        response.raise_for_status()
        payload = response.json()
        self.long_polled = bool(payload.get("long_poll"))
        if payload["status"] == "idle" or payload.get("job") is None:
            return None
        return LeasedJob(**payload["job"])

    def heartbeat(
        self,
        worker_id: str,
        job_id: str,
        lease_token: str,
        lease_ttl_seconds: int,
        handing_back: bool = False,
    ) -> dict[str, Any]:
        body = {
            "worker_id": worker_id,
            "job_id": job_id,
            "lease_token": lease_token,
            "lease_ttl_seconds": lease_ttl_seconds,
        }
        if handing_back:
            body["handing_back"] = True
        response = self._client.post("/v1/worker/heartbeat", json=body, timeout=self._lease_timeout)
        response.raise_for_status()
        return response.json()

    def complete(
        self,
        worker_id: str,
        job_id: str,
        lease_token: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        response = self._client.post(
            "/v1/worker/complete",
            json={
                "worker_id": worker_id,
                "job_id": job_id,
                "lease_token": lease_token,
                "result": result,
            },
            timeout=self._lease_timeout,
        )
        response.raise_for_status()
        return response.json()

    def note_code_task_redelivery(
        self, run_id: str, attempt: int, job_id: str, lease_token: str,
    ) -> dict[str, Any]:
        """Record that this attempt is a replay of interrupted work."""
        response = self._client.post(
            f"/v1/code-tasks/{run_id}/redelivered",
            json={"attempt": attempt, "job_id": job_id,
                  "lease_token": lease_token, "worker_id": self.worker_id},
        )
        response.raise_for_status()
        return response.json()

    def report_host_stall(self, stalled_seconds: float) -> dict[str, Any]:
        """Record that the machine stopped scheduling BOSS for this long."""
        response = self._client.post(
            "/v1/self/host-stall", json={"stalled_seconds": stalled_seconds})
        response.raise_for_status()
        return response.json()

    def create_openai_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/openai/plans", json=payload)
        response.raise_for_status()
        return response.json()

    def resume_agent_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        run_id = payload["run_id"]
        response = self._client.post(
            f"/v1/agent-runs/{run_id}/resume",
            json={key: payload[key] for key in ("worker_id", "job_id", "lease_token")},
        )
        response.raise_for_status()
        return response.json()

    def run_prd_turn(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post(f"/v1/prd-turns/{payload['turn_id']}/run", json={})
        response.raise_for_status()
        return response.json()

    def run_meeting_step(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/meetings/step", json=payload)
        response.raise_for_status()
        return response.json()

    def run_investigation(self, payload: dict[str, Any], *, rejoin: bool = False) -> dict[str, Any]:
        """Ask the API container to run one investigation — that is where the CLI lives."""
        response = self._client.post(
            f"/v1/investigations/{payload['investigation_id']}/run",
            # Its lease: the API spends for the investigation only under it (governed work).
            json={key: payload.get(key) for key in ("job_id", "worker_id", "lease_token")},
            headers=_rejoin_headers(rejoin))
        response.raise_for_status()
        return response.json()

    def run_pr_review_again(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to review one build's pull request again."""
        response = self._client.post(
            f"/v1/code-tasks/{payload['run_id']}/review-pr-again/run", json=payload)
        response.raise_for_status()
        return response.json()

    def run_repository_index(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to index one registered repository's branch into the knowledge
        graph under this job's lease (services/knowledge/repo_index.py)."""
        response = self._client.post(
            "/v1/knowledge/repositories/index/execute",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        response.raise_for_status()
        return response.json()

    def run_project_onboarding(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to run one pass of a project's onboarding agent under this
        job's lease (services/project_experience/onboarding.py)."""
        response = self._client.post(
            "/v1/projects/onboarding/execute",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        response.raise_for_status()
        return response.json()

    def run_project_seed(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to run one leased `project.seed` job (the rest of a new
        project's seed, bootstrap.seed_project_later)."""
        response = self._client.post(
            "/v1/projects/seed/execute",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        response.raise_for_status()
        return response.json()

    def run_staffing_judgment(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to run one leased step-staffing judgment (re-staff a run that
        started plain, or judge a saved schedule's prompt; step_staffing.execute_job)."""
        response = self._client.post(
            "/v1/workflows/staffing/execute",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        response.raise_for_status()
        return response.json()

    def run_push_pending(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to push a branch that waited for GitHub (github_outage)."""
        response = self._client.post(
            "/v1/repos/push-pending/execute",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        response.raise_for_status()
        return response.json()

    def run_engine_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to run Setup's write check for a model login (engine_policy)."""
        response = self._client.post(
            "/v1/setup/engine-check/execute",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        response.raise_for_status()
        return response.json()

    def run_acceptance_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to run one Acceptance check: its sealed sandbox lives there
        (the api service runs the sandbox entrypoint with NET_ADMIN; this container does not)."""
        response = self._client.post(
            "/v1/acceptance-checks/run",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        if response.status_code == 409:
            # The lease is gone (another worker has it, or it ran out): nothing to retry here.
            return {"status": "refused", "retry": False, "error": (response.text or "")[:300]}
        if response.status_code >= 500:
            raise StepCrashed(response.status_code, _detail_of(response))
        response.raise_for_status()
        return response.json()

    def run_validation_rerun(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to re-run a validator after an override (finding_overrides)."""
        response = self._client.post(f"/v1/validation-reruns/{payload['rerun_id']}/run", json={})
        response.raise_for_status()
        return response.json()

    def run_security_scan(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API container to run one security scan — the scanners live there (F4)."""
        response = self._client.post(f"/v1/security/scans/{payload['scan_id']}/run", json={})
        response.raise_for_status()
        return response.json()

    def run_discovery(self, payload: dict[str, Any], *, rejoin: bool = False) -> dict[str, Any]:
        """Ask the API container to run one leased Discovery job — that is where the CLI lives."""
        response = self._client.post(
            f"/v1/discoveries/{payload['run_id']}/execute",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")},
            headers=_rejoin_headers(rejoin))
        response.raise_for_status()
        return response.json()

    def run_stack_deploy(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API to apply one leased stack deployment — the host credentials live there."""
        response = self._client.post(
            f"/v1/deployments/stack/{payload['deployment_id']}/execute",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        response.raise_for_status()
        return response.json()

    def run_self_fix_build(self, payload: dict[str, Any], *, rejoin: bool = False) -> dict[str, Any]:
        """Ask the API to run one leased BOSS self-fix build (BOSS's own source lives there)."""
        response = self._client.post(
            f"/v1/self-fixes/{payload['self_fix_id']}/build",
            json={key: payload.get(key) for key in ("job_id", "worker_id", "lease_token",
                                                    "note")},
            headers=_rejoin_headers(rejoin))
        response.raise_for_status()
        return response.json()

    def run_infra_operation(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API to run one leased infrastructure operation (vault and host keys live there)."""
        response = self._client.post(
            "/v1/infra/platform/operations/execute",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        response.raise_for_status()
        return response.json()

    def run_host_deploy(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ask the API to apply one leased host deployment — the host key lives there."""
        response = self._client.post(
            f"/v1/delivery/deployments/{payload['deployment_run_id']}/apply",
            json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        if response.status_code in (404, 409):
            # The lease is gone or the run is: nothing to retry, so the job ends here.
            return {"status": "refused", "retry": False,
                    "error": (response.text or "")[:300]}
        response.raise_for_status()
        return response.json()

    def api_up(self) -> bool:
        """Does the API answer /health now (after it went away mid-request)?"""
        try:
            response = self._client.get("/health", timeout=self._lease_timeout)
            return response.status_code < 500
        except Exception:  # noqa: BLE001
            return False

    def run_code_task(self, payload: dict[str, Any], *, rejoin: bool = False) -> dict[str, Any]:
        response = self._client.post("/v1/code-tasks/step", json=payload,
                                     headers=_rejoin_headers(rejoin))
        # Operator/host 422 (claims frozen, missing sandbox task) is fail-closed:
        # return a terminal payload so execute_job can complete instead of DLQ.
        if response.status_code == 422:
            try:
                body = response.json()
            except Exception:  # noqa: BLE001
                body = {"detail": (response.text or "")[:400]}
            detail = ""
            if isinstance(body, dict):
                detail = str(body.get("detail") or body.get("error") or body)
            else:
                detail = str(body)
            blob = detail.lower()
            reason = (
                "microvm_claims_frozen"
                if "claim" in blob or "frozen" in blob
                else "sandbox_task_missing"
            )
            return {
                "status": "failed",
                "done": True,
                "error": detail or "sandbox request rejected (422)",
                "reason_code": reason,
                "failure_class": "needs_human",
                "http_status": 422,
            }
        if response.status_code >= 500:
            # Say WHAT crashed, not "500 Internal Server Error": this text becomes the job's
            # last error and the build's failure line, which is all the diagnosis has to go on.
            raise StepCrashed(response.status_code, _detail_of(response))
        response.raise_for_status()
        return response.json()

    def run_docs_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/docs/update/execute", json=payload)
        response.raise_for_status()
        return response.json()

    def run_quick_fix(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/quick-lane/step", json=payload)
        if response.status_code >= 500:
            raise StepCrashed(response.status_code, _detail_of(response))
        response.raise_for_status()
        return response.json()

    def create_pull_request_proposal(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/software-factory/proposals", json=payload)
        response.raise_for_status()
        return response.json()

    def merge_pull_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/software-factory/merges", json=payload)
        response.raise_for_status()
        return response.json()

    def merge_change_set(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/change-sets/{id}/merge/execute under the job's lease (a worker lease protocol):
        a refusal (409, a sentence) is the answer, not a crash."""
        response = self._client.post(f"/v1/change-sets/{payload['change_set_id']}/merge/execute",
                                     json={key: payload[key] for key in ("job_id", "worker_id", "lease_token")})
        if response.status_code in (404, 409, 422):
            body = response.json() if response.content else {}
            return {"status": "refused", **(body if isinstance(body, dict) else {})}
        response.raise_for_status()
        return response.json()

    def create_deployment(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/software-factory/deployments", json=payload)
        response.raise_for_status()
        return response.json()

    def servers_tick(self) -> dict[str, Any]:
        """Add a server's agent: advance due setups (key landed → … → ready) and read the health
        of watched servers (services/add_server.tick)."""
        response = self._client.post("/v1/servers/tick")
        response.raise_for_status()
        return response.json()

    def sweep_deployment_health(self) -> dict[str, Any]:
        """Probe every deployed target that is due for a health sample.

        Called on the worker's idle path. Goes through the API rather than calling `sweep()`
        in-process on purpose: probing a target resolves ITS credential and may SSH to the
        host to work out why it is unreachable, and the worker's settings object carries
        neither the artifact root nor the platform key that needs. The API has both.
        """
        response = self._client.post("/v1/delivery/health/sweep")
        response.raise_for_status()
        return response.json()

    def monitoring_tick(self) -> dict[str, Any]:
        """Run the monitor scheduler once (rule groups, synthetics, triage, notifications)."""
        response = self._client.post("/v1/monitoring/tick")
        response.raise_for_status()
        return response.json()

    def watch_running_tasks(self) -> dict[str, Any]:
        """Have the shepherd look at in-flight work and act on what is unmistakable.

        On the idle path with the health sweep: the worker is here because it has nothing to
        run, which is exactly when noticing that seven identical runs are queued costs
        nothing and saves a great deal.
        """
        response = self._client.post("/v1/shepherd/watch", json={})
        response.raise_for_status()
        return response.json()

    def shepherd_autopilot(self, project_id: str, limit: int = 10) -> dict[str, Any]:
        """Apply the remedies the shepherd already decided on.

        /shepherd/watch and /shepherd/sweep only ever PROPOSED. `act()` had no caller in the
        codebase, so every diagnosis sat in the ledger unapplied. This is what makes the
        shepherd act; the confirmation gate still holds back anything that spends.
        """
        response = self._client.post(
            "/v1/shepherd/autopilot",
            json={"project_id": project_id, "limit": limit, "actor": "shepherd"},
        )
        response.raise_for_status()
        return response.json()

    def tick_metatron_watch(self, project_id: str, actor: str = "system") -> dict[str, Any]:
        """The scheduled captain watch: observe and score goals, apply nothing. It runs the BOSS
        agent's own `captain_watch` action through the agent's press path (BOSSAPP-759). The
        always-on overwatch that APPLIED moves is retired: applying is a person's /overwatch or a
        press of the agent's offer."""
        response = self._client.post(
            "/v1/metatron/watch",
            json={"project_id": project_id, "actor": actor},
        )
        response.raise_for_status()
        return response.json()

    def tick_focused_agents(self, project_id: str, actor: str = "system") -> dict[str, Any]:
        """Always-on / hybrid focused agents whose interval elapsed or a wake event arrived."""
        response = self._client.post(
            "/v1/focused-agents/tick-all",
            json={"project_id": project_id, "actor": actor},
        )
        response.raise_for_status()
        return response.json()

    def tick_workflow_schedules(self, project_id: str = "") -> dict[str, Any]:
        """Start any workflow whose schedule has come round. "" ticks every live project the
        worker may operate in (BOSSAPP-1671); a project id ticks that one only."""
        body: dict[str, Any] = {"actor": "system"}
        if project_id:
            body["project_id"] = project_id
        response = self._client.post("/v1/delivery-workflows/schedules/tick", json=body)
        response.raise_for_status()
        return response.json()

    def tick_zero_token_jobs(self) -> dict[str, Any]:
        """Run the zero-token jobs whose cadence has come round, in every live project
        (BOSSAPP-1672). Each due job is claimed once, whichever worker or API process asks."""
        response = self._client.post("/v1/zero-token-jobs/tick", json={"actor": "system"})
        response.raise_for_status()
        return response.json()

    def knowledge_ingest_tick(self, *, sweep: bool = False) -> dict[str, Any]:
        """Capture the runs and incidents that just finished into the knowledge graph (the API's
        kg_ingest_queue, filled by database triggers); ``sweep`` also catches what they missed."""
        response = self._client.post("/v1/knowledge/ingest/tick", json={"sweep": sweep})
        response.raise_for_status()
        return response.json()

    def tick_bots(self, project_id: str | None = None) -> dict[str, Any]:
        """The bot clock (AP-P3, services/bots.py): fire every due bot trigger; the runs it
        admits come back to this worker's slots as `agent.run` jobs."""
        response = self._client.post("/v1/bots/tick", json={"project_id": project_id})
        response.raise_for_status()
        return response.json()

    def register_worker(self, project_id: str, worker_id: str, capabilities: list[str], *,
                        slots: int, busy_slots: int, host: str) -> dict[str, Any]:
        """Advertise this worker and its lease slots (AP-P3 §4.4 "Scaling"); re-sent every
        minute, so a worker that stops re-registering drops out of the live count."""
        response = self._client.post("/v1/workers/register", json={
            "project_id": project_id, "worker_id": worker_id, "capabilities": capabilities,
            "metadata": {"slots": slots, "busy_slots": busy_slots, "host": host},
            "actor": "system"})
        response.raise_for_status()
        return response.json()

    def ambient_tick(self) -> dict[str, Any]:
        """Autonomous agents' tick (services/ambient/chief_of_staff.py): expire leases, sweep the
        signal adapters, and let the Chief of Staff triage what is new. The API owns all of it
        (kill switch, envelope, guards); this only knocks."""
        response = self._client.post("/v1/ambient/tick", json={})
        response.raise_for_status()
        return response.json()

    def ambient_learning_tick(self) -> dict[str, Any]:
        """Continuous learning (BOSSAPP-911/912): the API runs the outcome sweep and the detectors
        for the projects that are due (bounded; cheap when nothing is due; no model call)."""
        response = self._client.post("/v1/ambient/learning/tick", json={})
        response.raise_for_status()
        return response.json()

    def improve_tick(self) -> dict[str, Any]:
        """Scorecard upkeep and, once a day, the Improve BOSS / heartbeat send (the API owns
        both; this only knocks). Cheap when nothing is due."""
        response = self._client.post("/v1/telemetry/tick", json={})
        response.raise_for_status()
        return response.json()

    def recheck_setup(self, project_id: str) -> dict[str, Any]:
        """Re-prove Setup's rows whose last check is over a day old."""
        response = self._client.post(
            "/v1/setup/checks",
            json={"project_id": project_id, "actor": "system", "target": "stale"},
        )
        response.raise_for_status()
        return response.json()

    def tick_subscription_keepalive(self, project_id: str) -> dict[str, Any]:
        """Hourly keep-alive for connected subscription logins (Codex et al.)."""
        response = self._client.post(
            "/v1/setup/subscriptions/keep-alive",
            json={"project_id": project_id, "actor": "system"},
        )
        response.raise_for_status()
        return response.json()

    def tick_agent_processes(self, project_id: str, actor: str = "system") -> dict[str, Any]:
        """Advance waiting/running agent-process handoffs."""
        response = self._client.post(
            "/v1/agent-processes/tick-all",
            json={"project_id": project_id, "actor": actor},
        )
        response.raise_for_status()
        return response.json()

    def tick_factory_flow(self, project_id: str, actor: str = "system") -> dict[str, Any]:
        """Observe factory/swarm stalls and record findings. Never edits code."""
        response = self._client.post(
            "/v1/factory/flow/tick",
            json={"project_id": project_id, "actor": actor},
        )
        response.raise_for_status()
        return response.json()

    def tick_agent_wakeups(self, project_id: str = "") -> dict[str, Any]:
        """Fire monitors and schedules that are due.

        Bounded per sweep: this is the one loop that spends model budget with nobody at the
        keyboard, so it starts a handful of turns and comes back next tick rather than
        draining the queue in one go.
        """
        response = self._client.post(
            "/v1/agent/wakeups/tick",
            json={"project_id": project_id, "limit": 5},
        )
        response.raise_for_status()
        return response.json()

    def tick_process_manager(self, project_id: str, actor: str = "system") -> dict[str, Any]:
        """Always-on Project Manager steward cycle. Fail-closed; never invents scores."""
        response = self._client.post(
            "/v1/process-manager/tick",
            json={"project_id": project_id, "actor": actor},
        )
        response.raise_for_status()
        return response.json()

    def sweep_qa_benchmark_evaluations(self) -> dict[str, Any]:
        """Persist changed terminal benchmark reports as tuning evidence snapshots.

        Unlike an improvement rollout, this is analysis-only: the API does not create
        a candidate diff, spend budget, or apply any configuration. It may advance a
        measurement baseline after the separately governed rollout is already complete.
        """
        response = self._client.post("/v1/qa/benchmark-apps/tuning-sweep", json={})
        response.raise_for_status()
        return response.json()

    def run_delivery_capabilities(self, project_id: str) -> dict[str, Any]:
        """Advance customer delivery workflows that have work ready.

        Product workflows only. BOSS's own definitions are driven by the machinery that has
        always driven them — a runner reaching across the namespace could execute the governed
        coding pipeline twice.
        """
        response = self._client.post(
            "/v1/delivery-workflows/run-capabilities",
            json={"project_id": project_id, "worker_id": "boss-worker"},
        )
        response.raise_for_status()
        return response.json()

    def prune_activity_log(self) -> dict[str, Any]:
        """Age captured transcripts out of the activity log past the retention window.

        Goes through the API rather than the worker touching the database directly, like every
        other sweep here: one place owns the retention floor, so it cannot be shortened by
        deploying a differently-configured worker.
        """
        response = self._client.post("/v1/activity/retention/prune", json={})
        response.raise_for_status()
        return response.json()

    def migrate_run_data(self) -> dict[str, Any]:
        """Run data encryption's background batch (BOSSAPP-1522): seal legacy rows, re-wrap keys
        during a rotation. Through the API, like every sweep: one place owns the work."""
        response = self._client.post("/v1/run-data/migrate", json={})
        response.raise_for_status()
        return response.json()

    def acquire_model_gateway_lease(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/model-gateway/leases", json=payload)
        response.raise_for_status()
        return response.json()

    def heartbeat_model_gateway_lease(
        self, lease_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/model-gateway/leases/{lease_id}/heartbeat", json=payload
        )
        response.raise_for_status()
        return response.json()

    def start_model_gateway_invocation(
        self, lease_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/model-gateway/leases/{lease_id}/invocations", json=payload
        )
        response.raise_for_status()
        return response.json()

    def settle_model_gateway_invocation(
        self, lease_id: str, invocation_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/model-gateway/leases/{lease_id}/invocations/{invocation_id}/settle",
            json=payload,
        )
        response.raise_for_status()
        return response.json()

    def release_model_gateway_lease(
        self, lease_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/model-gateway/leases/{lease_id}/release", json=payload
        )
        response.raise_for_status()
        return response.json()

    def create_infra_droplet(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/infra/droplets", json=payload)
        response.raise_for_status()
        return response.json()

    def terminate_infra_resource(
        self, resource_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/infra/resources/{resource_id}/terminate",
            json=payload,
        )
        response.raise_for_status()
        return response.json()

    def deliver_outbox_message(
        self, message_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/comms/outbox/{message_id}/deliver", json=payload
        )
        response.raise_for_status()
        return response.json()

    def dispatch_a2a_message(
        self, message_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/a2a/messages/{message_id}/dispatch", json=payload
        )
        response.raise_for_status()
        return response.json()

    def deliver_webhook(
        self, delivery_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/webhook-deliveries/{delivery_id}/deliver", json=payload
        )
        response.raise_for_status()
        return response.json()

    def run_github_community_job(
        self, job_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/github/community/jobs/{job_id}/execute", json=payload
        )
        response.raise_for_status()
        return response.json()

    def run_github_reconciliation(
        self, run_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/github/reconciliation-runs/{run_id}/execute",
            json=payload,
        )
        response.raise_for_status()
        return response.json()

    def invoke_skill(
        self, skill_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/v1/skills/{skill_id}/invoke", json=payload
        )
        response.raise_for_status()
        return response.json()

    def sync_provider_resources(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post("/v1/resources/sync", json=payload)
        response.raise_for_status()
        return response.json()

    def sync_work_tracker(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post(
            "/v1/work-orchestration/tracker-sync/execute",
            json=payload,
        )
        response.raise_for_status()
        return response.json()

    def run_agent_studio(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run one leased Agent Studio job through the API's governed agent pipeline."""
        response = self._client.post("/v1/agent-studio/runs/execute", json=payload)
        response.raise_for_status()
        return response.json()

    def run_orchestrator_next_move(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post(
            "/v1/orchestration/next-move/execute",
            json=payload,
        )
        response.raise_for_status()
        return response.json()

    def fail(
        self,
        worker_id: str,
        job_id: str,
        lease_token: str,
        error: dict[str, Any],
        retryable: bool,
        retry_delay_seconds: int,
    ) -> dict[str, Any]:
        body = {
            "worker_id": worker_id,
            "job_id": job_id,
            "lease_token": lease_token,
            "error": error,
            "retryable": retryable,
            "retry_delay_seconds": retry_delay_seconds,
        }
        # ONE RETRY ON A DROPPED CONNECTION. After the step endpoint 500s the server closes the
        # pooled connection, and this report went out on it: "Connection reset by peer", the
        # failure was never recorded, and the job sat until its lease expired and ran again --
        # the same crash, every five minutes, for hours (laptop, 2026-11-07).
        for attempt in (1, 2):
            try:
                response = self._client.post("/v1/worker/fail", json=body,
                                             timeout=self._lease_timeout)
                break
            except httpx.TransportError:
                if attempt == 2:
                    raise
        response.raise_for_status()
        return response.json()
