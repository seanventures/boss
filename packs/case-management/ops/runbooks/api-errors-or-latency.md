# Case API errors or slow responses

**Fires on:** `case-api-error-rate`, `case-api-latency-p95` (the data plane).

1. Open the Vigil incident. It holds the root-cause card: cause, first failure, impact, the
   evidence, and the change behind it when there was one.
2. If the card names a release, the proposed fix is already a governed BOSS code task. Review
   its pull request like any other; Vigil deploys it only after the build passed its gates and a
   person merged it.
3. After the deploy, Vigil holds the metric to its SLO for the verification window and closes
   the incident only when it recovered. If it did not, it investigates again, or escalates here.
4. If the card says the cause is unknown, check the case store's saturation panel and the
   recent overlay changes before touching code.
