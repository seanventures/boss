"""The preview's golden journeys (BOSSAPP-1284) and the feature freeze's green-day counter
(BOSSAPP-1285): `definitions` (one JSON file per journey under defs/, plus J1–J9 core registry),
`runner` (play a journey against an install's API, judge it with the Acceptance Agent's verdict
module), `results` (one row per journey per day per host; the counter), `scorecard` (Executive
Factory Scorecard), `plane_reporter` (daily Plane summary hook), and `fakes` (the stand-ins a
journey starts)."""
