# An SLA timer breached

1. `POST /api/sla/sweep` (claims manager) lists the claims with the timer and the assignee.
2. First contact breached: the assignee calls now and records the contact; if they are away,
   reassign (senior adjuster or above) to the suggested adjuster.
3. Decision breached: check the workspace's payout blockers (open flags, coverage, reserve) and
   the approvals waiting; chase the one that holds the claim.
4. Many breaches at once: look at the FNOL volume (a storm) and the queue mix; raise it with the
   claims manager, who may change `rules.sla_targets` or staffing through the overlay.
