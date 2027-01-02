"""The perf_budget tier's dataset: the volume an install that has been used for months holds,
written straight into the STACK'S OWN database (the URL comes from the stack's state, never an
operator's) with set-based SQL, so a million graph edges take seconds, not minutes.

    about 30 projects, each with jobs, meetings and decisions
    a few thousand finished jobs (none queued: the worker must not pick them up)
    a large knowledge graph on the project the pages open: ~100k nodes and ~1M kg_edges
    and the harness's own perf volume (tests/e2e/harness/perf_seed.py: tasks, decisions,
    builds, workflow runs, events) on top

Deterministic (generate_series, no randomness), idempotent (ON CONFLICT DO NOTHING), and every row
carries a `perfb` marker in its id so it can be told from what the product wrote.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

PROJECT = "boss-dogfood"


@dataclass(frozen=True)
class Scale:
    projects: int = 30
    jobs: int = 3000
    meetings: int = 240
    kg_nodes: int = 100_000
    kg_edges_per_node: int = 10          # 1,000,000 edges at the default nodes

    @property
    def kg_edges(self) -> int:
        return self.kg_nodes * self.kg_edges_per_node


def seed(url: str, scale: Scale = Scale()) -> dict[str, float]:
    """Write the dataset; returns what was written (counts) and how long it took (seconds)."""
    import psycopg

    url = url.replace("postgresql+psycopg://", "postgresql://")
    t0 = time.time()
    out: dict[str, float] = {}
    with psycopg.connect(url, autocommit=False) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL synchronous_commit = off")
        ws = cur.execute("SELECT workspace_id FROM projects WHERE id = %s", (PROJECT,)).fetchone()
        if ws is None:
            raise RuntimeError(f"the stack has no project {PROJECT} to seed beside")
        p = {"w": ws[0], "n": scale.projects, "project": PROJECT}
        cur.execute(
            "INSERT INTO projects (id, workspace_id, name, slug, description) "
            "SELECT 'perfb-p' || lpad(g::text, 2, '0'), %(w)s, 'Perf project ' || g, "
            "'perfb-p' || lpad(g::text, 2, '0'), 'Seeded by the perf_budget tier' "
            "FROM generate_series(1, %(n)s) g ON CONFLICT DO NOTHING", p)
        out["projects"] = scale.projects

        # Jobs: finished ones only, spread over the projects (a third on the project the pages
        # open) and the last 30 days, in the kinds an install runs most.
        cur.execute(
            "INSERT INTO jobs (id, project_id, kind, priority, status, payload, attempt, "
            "created_at, updated_at, run_after) "
            "SELECT 'job_perfb_' || g, "
            "  CASE WHEN g %% 3 = 0 THEN %(project)s ELSE 'perfb-p' || lpad((1 + g %% %(n)s)::text, 2, '0') END, "
            "  (ARRAY['code_task.run', 'workflow.step', 'meeting.step', 'knowledge.embed', "
            "         'knowledge.repository.index', 'agent.turn'])[1 + g %% 6], "
            "  100, (ARRAY['completed', 'completed', 'completed', 'failed', 'cancelled'])[1 + g %% 5], "
            "  jsonb_build_object('seeded', 'perfb', 'n', g), 1, "
            "  now() - (g || ' minutes')::interval * 14, now() - (g || ' minutes')::interval * 14, "
            "  now() - (g || ' minutes')::interval * 14 "
            "FROM generate_series(1, %(jobs)s) g ON CONFLICT DO NOTHING", {**p, "jobs": scale.jobs})
        out["jobs"] = scale.jobs

        cur.execute(
            "INSERT INTO meetings (id, project_id, title, purpose, status, participants, agenda, "
            "decisions, created_by, created_at, updated_at, completed_at) "
            "SELECT 'mtg_perfb_' || g, "
            "  CASE WHEN g %% 2 = 0 THEN %(project)s ELSE 'perfb-p' || lpad((1 + g %% %(n)s)::text, 2, '0') END, "
            "  'Perf panel ' || g, 'Seeded panel for the perf budget', "
            "  (ARRAY['completed', 'completed', 'scheduled', 'blocked'])[1 + g %% 4], "
            "  '[\"vp_engineering\", \"staff_engineer\", \"qa_lead\"]'::jsonb, "
            "  '[{\"item\": \"scope\"}, {\"item\": \"risks\"}]'::jsonb, '[]'::jsonb, 'ceo', "
            "  now() - (g || ' hours')::interval, now() - (g || ' hours')::interval, "
            "  CASE WHEN g %% 4 < 2 THEN now() - (g || ' hours')::interval END "
            "FROM generate_series(1, %(m)s) g ON CONFLICT DO NOTHING", {**p, "m": scale.meetings})
        out["meetings"] = scale.meetings

        # The knowledge graph of one big repository: files, modules and symbols, each node with
        # ten edges to nodes further on (distinct per node, so the unique key holds).
        tk = time.time()
        cur.execute(
            "INSERT INTO kg_nodes (id, project_id, kind, node_key, name, attrs, source, repo, path, "
            "body) "
            "SELECT 'kgn_perfb_' || g, %(project)s, "
            "  (ARRAY['symbol', 'symbol', 'symbol', 'file', 'module', 'endpoint', 'table'])[1 + g %% 7], "
            "  'perfb/' || g, 'perf_symbol_' || g, '{}'::jsonb, 'perf_seed', 'e2e-org/perf-monorepo', "
            "  'src/pkg' || (g %% 400) || '/file' || (g %% 2500) || '.py', "
            "  'def perf_symbol_' || g || '(): seeded for the perf budget' "
            "FROM generate_series(0, %(nodes)s - 1) g ON CONFLICT DO NOTHING",
            {**p, "nodes": scale.kg_nodes})
        cur.execute(
            "INSERT INTO kg_edges (id, project_id, src_id, dst_id, kind, source) "
            "SELECT 'kge_perfb_' || g, %(project)s, 'kgn_perfb_' || (g %% %(nodes)s), "
            "  'kgn_perfb_' || (((g %% %(nodes)s) + 1 + g / %(nodes)s) %% %(nodes)s), "
            "  (ARRAY['calls', 'imports', 'defines', 'depends_on', 'reads', 'writes', 'tests'])[1 + (g / %(nodes)s) %% 7], "
            "  'perf_seed' "
            "FROM generate_series(0, %(edges)s - 1) g ON CONFLICT DO NOTHING",
            {**p, "nodes": scale.kg_nodes, "edges": scale.kg_edges})
        out["kg_nodes"] = scale.kg_nodes
        out["kg_edges"] = scale.kg_edges
        out["kg_seconds"] = round(time.time() - tk, 1)
        conn.commit()
    with psycopg.connect(url, autocommit=True) as conn:
        # The planner must see the volume, as autovacuum would have shown it on an install.
        for table in ("jobs", "meetings", "projects", "kg_nodes", "kg_edges"):
            conn.execute(f"ANALYZE {table}")
    out["seconds"] = round(time.time() - t0, 1)
    return out
