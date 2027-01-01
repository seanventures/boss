# A chargeback window is about to close

**Signal:** a dispute's `file_chargeback` SLA clock is `at_risk` (inside
`rules.chargeback_filing_buffer_days` of the reason code's window) or the
`chargeback-window-closing` alert fired.

1. Open the queue filtered to **SLA: at risk** and sort by next due.
2. For each dispute: make sure it is claimed, has at least `rules.evidence_required_to_file`
   pieces of evidence, and file the chargeback. Filing after the window is refused by the
   network (`deadline_passed`).
3. If evidence cannot arrive in time, a supervisor decides: file with what is there, or reject
   with the reason (any provisional credit is then proposed for reversal, for approval).
4. If many disputes are at risk at once, the Vigil task `disputes-sla-breach-risk` projects the
   breach time; reassign work from the queue.
