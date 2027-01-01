"use client";
/** Which `CaseApi` the running app uses: the pack API behind the web server, or the seeded mock
 *  (`NEXT_PUBLIC_CASE_API_MODE=mock`, or `?mock=<user-id>` in a demo to act as a persona). */
import { httpCaseApi, type CaseApi } from "./client";
import { mockCaseApi } from "./mock";

let cached: CaseApi | null = null;

export function appApi(): CaseApi {
  if (cached) return cached;
  const params = typeof window !== "undefined" ? new URLSearchParams(window.location.search) : null;
  const persona = params?.get("mock");
  cached = persona || process.env.NEXT_PUBLIC_CASE_API_MODE === "mock"
    ? mockCaseApi({ user: persona ?? undefined })
    : httpCaseApi();
  return cached;
}
