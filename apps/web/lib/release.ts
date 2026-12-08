/**
 * WHICH BOSS THIS IS, FROM ONE PLACE.
 *
 * The console showed no release at all (the avatar menu said "Community" and nothing else), and
 * every version string the build carried was stale: package.json and the engine said
 * 1.0.0-rc.10.32 and the API's X-Boss-Version said 0.2.1, because cutting 1.0.1 → 1.3.1 bumped
 * only the Helm chart and the README. So an operator on 1.3.1 could not tell from Setup, the
 * menu or the sign-in page what they were running.
 *
 * The version is this package's own `version`, which the release sets together with the root
 * package.json, engine/pyproject.toml, boss_engine.__version__, api/openapi.yaml and the Helm
 * chart's appVersion (engine/tests/test_distribution_contract.py keeps them equal, and
 * scripts/tests/test_install_pages_name_the_latest_release.py keeps the install pages on it).
 * Every screen that names the release reads it from here; none types it.
 */
import pkg from "../package.json";

/** The release as published, e.g. "1.4.0". */
export const BOSS_VERSION: string = String(pkg.version);

/** The git tag the release was cut as, e.g. "v1.4.0". */
export const BOSS_RELEASE_TAG = `v${BOSS_VERSION}`;

/** A pre-release is spelled with a hyphen (1.0.0-rc.10.32); a release is plain x.y.z. */
export const BOSS_IS_PRERELEASE = BOSS_VERSION.includes("-");

/** What the console calls itself: "BOSS Community 1.4.0". */
export function bossProductLabel(edition = "Community"): string {
  return `BOSS ${edition} ${BOSS_VERSION}`;
}

/** The release's notes on GitHub. */
export const BOSS_RELEASE_URL = `https://github.com/seanventures/boss/releases/tag/${BOSS_RELEASE_TAG}`;
