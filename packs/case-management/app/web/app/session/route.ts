/** Sign in (POST, a form with `token`) and sign out (POST with `signout`). The token is an API
 *  token the admin issued (case-core's CASE_MGMT_TOKEN_DIGESTS); it is stored httpOnly. */
import { sessionCookie } from "../../lib/proxy";

export const dynamic = "force-dynamic";

export async function POST(req: Request) {
  const form = await req.formData();
  const token = String(form.get("token") ?? "").trim();
  const secure = new URL(req.url).protocol === "https:";
  const out = form.has("signout") || !token ? null : token;
  return new Response(null, {
    status: 303,
    headers: { Location: out ? "/" : "/signin", "Set-Cookie": sessionCookie(out, secure) },
  });
}
