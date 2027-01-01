/** The web server's own health route (the app runtime contract: boss.preview.health). */
export const dynamic = "force-dynamic";
export function GET() { return Response.json({ ok: true, service: "case-mgmt-web" }); }
