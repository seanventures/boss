# The payment rail declines payouts

1. Open the payout in the claim workspace: `decline_reason` says why (`account_closed`,
   `payee_verification_failed`, `over_rail_limit`, or `rail_<code>`).
2. Account problems: contact the payee for corrected details, then request a new payout (the
   declined amount is free again; the new one needs a fresh approval).
3. Several declines in an hour (alert `claims-payouts-declining`): check the rail's health on
   `/readyz` and the payments connector's configuration before retrying anything. A payout is
   idempotent on its id, so a retry never pays twice.
