# S6 console gaps vs wireframes (BOSSAPP-1678)

Built vs `boss-ops-radar/wireframes.html` rev 2. P0 = wrong or broken, P1 = missing vs wireframe, P2 = polish.
Drive to zero; S4-blocked items close when `vigil/s4-pipeline` lands.

## Open
- [S4] New task › 2 Signals: Grafana import (read → panel kind chips → confirm) needs the S4 import route.
- [S4] New task › 5 Try it (dry run) and 9 Create task need S4 routes.
- [S4] Tasks list: schedule in words, next run, outputs, cost/mo and Run now need S4 task rows (today: the run index grouped by task).
- [S4] Signals tab: signal sets list + re-import diff.
- [S4] Run view: per-step time and tokens, live shard state, Rerun a period.
- [S4] Report: Open in Confluence (publish through approve-diff).
- [S4] Health heatmap per day: needs per-day scores in the run's files (`health.json` `daily` or report JSON).
- [S5] Problem detail: validation checks, tickets, feedback (Confirm / Not an anomaly / Wrong cause), Create fix; health-skill context card.
- [S5] Health skill editor/detail (YAML with SLIs, outage rule, repos, logs, hosts by vault ref, runbook, owner); import from file.
- Walk: screenshots at 1440/1024/768/390 for every screen, compared side by side with the wireframe.

## Closed
