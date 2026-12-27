"""G23: a preview runs the app the build DECLARED, never the folder a stale run context names.

Marquee Retail (crun_8fe4d3f0): an npm-workspaces monorepo with apps/api (Express) and
apps/web (Next.js). The change wrote a root boss.preview.command (migrate, seed, start the API
on 127.0.0.1:4100, then `next build` / `next start` on $PORT) and boss.preview.app =
node:apps/web. The run's app map still named apps/api, and the preview launcher went straight
into that folder: `@lumen/api dev` on $PORT, `no_page_at_root`, twice. how_app_runs, asked the
same question, answered with the declaration.

Every preview start path goes through local_preview_command; it must give the same answer as
how_app_runs whenever the build declared one. No npm runs here.
"""
from __future__ import annotations

import json

from boss_engine.services import preview_service as ps

ROOT_COMMAND = ("npm run db:migrate && npm run db:seed && "
                "(HOST=127.0.0.1 PORT=4100 npm --workspace @lumen/api start &) && "
                "cd apps/web && npx next build && npx next start -H 0.0.0.0 -p $PORT")


def _marquee(tmp_path, *, declare_command: bool = True, declare_app: bool = True):
    (tmp_path / "package.json").write_text(json.dumps({
        "name": "lumen-market", "private": True, "workspaces": ["apps/*", "packages/*"],
        "scripts": {"dev": "npm run dev --workspaces --if-present"},
        "devDependencies": {"@playwright/test": "1.60.0"},
    }))
    api = tmp_path / "apps" / "api"
    api.mkdir(parents=True)
    (api / "package.json").write_text(json.dumps({
        "name": "@lumen/api",
        "scripts": {"dev": "ts-node src/index.ts", "start": "node dist/index.js"},
        "dependencies": {"express": "^4.19.0"}, "devDependencies": {"vite": "^5.3.1"},
    }))
    (api / "boss.preview.command").write_text("npx ts-node src/index.ts\n")
    web = tmp_path / "apps" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text(json.dumps({
        "name": "@lumen/web",
        "scripts": {"dev": "next dev", "build": "next build", "start": "next start"},
        "dependencies": {"next": "14.2.5", "react": "18.3.1"},
    }))
    (web / "app").mkdir()
    (web / "app" / "page.tsx").write_text("export default function Home() { return null }\n")
    if declare_command:
        (tmp_path / "boss.preview.command").write_text(ROOT_COMMAND + "\n")
    if declare_app:
        (tmp_path / "boss.preview.app").write_text("node:apps/web\n")
    return tmp_path


def _stale_run():
    # What crun_8fe4d3f0 carried: an app map and app_dir naming the API.
    return {
        "id": "crun_marquee", "project_id": "prj_marquee",
        "spec": {"owner": "local_marquee-retail", "repo": "lumen-market"},
        "finalize_ctx": {
            "app_dir": "apps/api",
            "app_map": {"root_path": "apps/api", "path": "/apps/api", "kind": "code",
                        "run": {"command": "npx ts-node src/index.ts"}},
        },
    }


LINEAGE = ["apps/web/package.json", "boss.preview.command", "boss.preview.app", "package.json",
           "apps/web/app/page.tsx", "apps/api/src/index.ts"]


def test_the_root_declaration_wins_over_the_folder_the_run_names(tmp_path):
    root = _marquee(tmp_path)
    named = ps.named_app_directory(_stale_run())
    assert named == "apps/api"            # the stale fact the launcher was handed

    command = ps.local_preview_command(root, LINEAGE, named)
    plan = ps.how_app_runs(root, LINEAGE)
    assert plan is not None and plan.source == "declared" and plan.declared_in == "."
    assert command == plan.command, "the preview and how_app_runs must give ONE answer"
    shell = command[2]
    assert "next start" in shell and "next build" in shell
    assert "ts-node" not in shell and not shell.startswith("cd apps/api"), shell


def test_a_declared_app_wins_over_the_folder_the_run_names(tmp_path):
    root = _marquee(tmp_path, declare_command=False)
    lineage = [f for f in LINEAGE if f != "boss.preview.command"]
    command = ps.local_preview_command(root, lineage, "apps/api")
    plan = ps.how_app_runs(root, lineage)
    assert plan is not None and plan.source == "derived" and plan.entry == ("node", "apps/web")
    assert command == plan.command
    assert "apps/web" in command[-1] and "ts-node" not in command[-1], command


def test_with_nothing_declared_the_named_folder_still_decides(tmp_path):
    root = _marquee(tmp_path, declare_command=False, declare_app=False)
    lineage = ["apps/api/src/index.ts"]
    command = ps.local_preview_command(root, lineage, "apps/api")
    assert command is not None and command[2].startswith("cd apps/api && "), command


def test_another_apps_root_declaration_does_not_hijack_this_lineage(tmp_path):
    # The ownership rule stays: a root declaration this lineage never wrote is not its answer.
    root = _marquee(tmp_path, declare_app=False)
    lineage = ["apps/api/src/index.ts"]
    command = ps.local_preview_command(root, lineage, "apps/api")
    assert command is not None and command[2].startswith("cd apps/api && "), command
    assert "next start" not in command[2]
