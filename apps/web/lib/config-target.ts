/**
 * A CONFIG FOLDER TARGET'S URLS, said before Create (BOSSAPP-1593, gaps 2 and 7).
 *
 * The health URL is the only host the contract tests and the Acceptance Agent may reach. A
 * loopback address (localhost, 127.0.0.1, ::1) is never reachable from the Acceptance Agent's
 * sealed sandbox, and on an install it is BOSS's own container, not the gateway's machine: the
 * run then said only "no response". The sheet says so as the person types; the engine says it
 * again on the run (target_reach).
 */

const LOOPBACK = /^(localhost|127(?:\.\d{1,3}){3}|\[?::1\]?|0\.0\.0\.0)$/i;

/** The URL's host when it is a loopback address, else null. */
export function loopbackHost(url: string): string | null {
  try {
    const host = new URL(url.trim()).hostname.toLowerCase();
    return LOOPBACK.test(host) || host.endsWith(".localhost") ? host : null;
  } catch {
    return null;
  }
}

/** Why a health URL will not be reachable from BOSS's checks, in the person's words, or null. */
export function healthUrlHint(url: string): string | null {
  const host = loopbackHost(url);
  if (!host) return null;
  return `${host} is a loopback address: the Acceptance Agent's sealed sandbox cannot reach it, and on an install it is BOSS's own container. `
    + "Use the gateway machine's address, or host.docker.internal for a gateway on the install machine.";
}

/** A reload URL the route would refuse, said before sending (the route checks it again), or null. */
export function reloadUrlProblem(url: string): string | null {
  const u = url.trim();
  if (!u) return null;
  if (!/^https?:\/\//i.test(u)) return "Reload URL is an http(s) URL, such as https://192.0.2.10:8443/-/reload.";
  return null;
}
