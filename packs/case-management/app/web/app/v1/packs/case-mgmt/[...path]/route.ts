/** Every /v1/packs/case-mgmt/* call goes to the pack API with the session's bearer token. */
import { forward } from "../../../../../lib/proxy";

export const dynamic = "force-dynamic";
const handle = (req: Request) => forward(req);
export { handle as GET, handle as POST, handle as PUT, handle as PATCH, handle as DELETE };
