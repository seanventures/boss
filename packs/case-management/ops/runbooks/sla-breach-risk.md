# SLA breach risk in a queue

**Fires on:** the `sla-breach-risk` Vigil task, sent to the queue owner and the MLRO.

1. The finding says how many alerts will breach within the horizon at the current clearance
   rate.
2. Reassign work (bulk reassign is audited) or add people to the queue. Vigil never changes
   assignments on its own.
3. If breach risk recurs every week at the same hour, ask the Customization Agent to change
   the queue's SLA hours or routing through the overlay.
