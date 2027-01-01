/**
 * The seeded stand-in for demos and tests. Its data IS the API's answers: fixture.json is produced
 * by driving the real pack API through a synthetic scenario, and a Python test fails when the two
 * drift (engine/tests/packs_reg_change/test_web_fixture_matches_the_api.py). Writes apply the same
 * rules the API does for the cases a screen shows (statement, evidence, four-eyes), so views are
 * exercised against realistic refusals too.
 */
import fixture from "./fixture.json";
import { ApiError, exportPath, type RegApi } from "./client";
import type {
  Attestation, ControlDetail, Filters, Gap, Inbox, Me, Register, Report, ReportRow,
} from "./types";

type Fixture = {
  me: Record<string, Me>;
  register: Register;
  controls: Record<string, ControlDetail>;
  inbox: Record<string, Inbox>;
  gaps: { items: Gap[] };
  report: Report;
};

const clone = <T,>(v: T): T => JSON.parse(JSON.stringify(v)) as T;
const SAFE_LINK = /^(https:\/\/[^\s<>"']+|boss:\/\/[A-Za-z0-9._/:-]+)$/;

export const MOCK_USERS = Object.keys((fixture as unknown as Fixture).me);

function filterRows(rows: ReportRow[], f: Filters): ReportRow[] {
  return rows.filter((r) => (!f.regulation || r.obligation.regulation === f.regulation)
    && (!f.version || r.obligation.version === f.version)
    && (!f.status || r.status === f.status));
}

export function mockRegApi(user = "owner-2", opts: { delayMs?: number } = {}): RegApi {
  const data = clone(fixture as unknown as Fixture);
  const wait = <T,>(v: T): Promise<T> => new Promise((res) => setTimeout(() => res(clone(v)), opts.delayMs ?? 0));
  const refuse = (status: number, code: string, reason: string): never => {
    throw new ApiError({ status, code, reason });
  };
  const me = data.me[user] ?? { id: user, roles: [], display_name: user, can_assign: false, can_review: false };
  const findItem = (id: string) => {
    for (const box of Object.values(data.inbox)) {
      const it = box.items.find((i) => i.attestation.id === id);
      if (it) return it;
    }
    return refuse(404, "not_found", `no attestation ${id}`);
  };
  const update = (att: Attestation) => {
    for (const box of Object.values(data.inbox)) {
      box.items = box.items.map((i) => (i.attestation.id === att.id ? { ...i, attestation: att } : i));
    }
    const ctl = data.controls[att.control_id];
    if (ctl) {
      ctl.history = ctl.history.map((h) => (h.id === att.id ? att : h));
      if (ctl.current?.id === att.id) ctl.current = att;
      if (att.status === "attested") ctl.status = "attested";
    }
  };
  return {
    me: () => wait(me),
    register: (f) => wait({ ...data.register, rows: filterRows(data.register.rows, f) }),
    control: (id) => (data.controls[id] ? wait(data.controls[id]) : Promise.reject(new ApiError({ status: 404, code: "unknown_control", reason: `no control ${id}` }))),
    assignOwner: async (cid, owner) => {
      if (!me.can_assign) refuse(403, "not_allowed", "only compliance_admin or compliance_lead assigns control owners");
      if (!data.controls[cid]) refuse(404, "unknown_control", `no control ${cid}`);
      data.controls[cid].owner_id = owner;
      return wait({ control_id: cid, owner_id: owner });
    },
    // The API recomputes the inbox each time; here: drop what no longer waits on this person.
    inbox: () => {
      const box = data.inbox[user] ?? { items: [], min_evidence: 1 };
      return wait({ ...box, items: box.items.filter(({ why, attestation: a }) => a.status !== "attested"
        && (why === "attest" ? a.status === "open" || a.status === "returned"
          : why === "review" ? a.status === "pending_review" && a.signer_id !== user
          : why === "close_exception" ? a.status === "exception" : true)) });
    },
    submit: async (id, statement, links, outcome = "effective") => {
      const it = findItem(id);
      const a = it.attestation;
      if (a.owner_id !== user) refuse(403, "not_owner", "only the control owner signs its attestation");
      if (a.status !== "open" && a.status !== "returned") refuse(409, "not_open", `this attestation is ${a.status}`);
      if (!statement.trim()) refuse(422, "no_statement", "write the attestation statement");
      const known = new Set(it.evidence_options.map((e) => e.id));
      const bad = links.find((l) => !known.has(l) && !SAFE_LINK.test(l));
      if (bad) refuse(422, "bad_evidence_link", `evidence must be an evidence id of this control, an https:// link or a boss:// reference: ${bad}`);
      if (outcome === "effective" && links.length < (data.inbox[user]?.min_evidence ?? 1)) refuse(422, "needs_evidence", "attach at least 1 evidence link(s)");
      const now = new Date().toISOString();
      const next: Attestation = {
        ...a, status: outcome === "exception" ? "exception" : a.maker_checker ? "pending_review" : "attested",
        outcome, exception_raised_by: outcome === "exception" ? user : null, statement: statement.trim(),
        evidence_links: [...new Set(links)], signer_id: user, signed_at: now, checker_id: null,
        reviewed_at: null, review_note: "", payload_sha256: "mock-" + id,
      };
      update(next);
      return wait(next);
    },
    review: async (id, approve, note) => {
      const a = findItem(id).attestation;
      if (a.status !== "pending_review") refuse(409, "not_pending", `this attestation is ${a.status}`);
      if (a.signer_id === user) refuse(403, "four_eyes", "the signer cannot review their own attestation");
      if (!me.can_review) refuse(403, "not_checker", "reviewing needs the compliance_reviewer role");
      if (!approve && !note.trim()) refuse(422, "needs_reason", "say why it goes back to the owner");
      const next: Attestation = { ...a, status: approve ? "attested" : "returned", checker_id: user, reviewed_at: new Date().toISOString(), review_note: note.trim() };
      update(next);
      return wait(next);
    },
    closeException: async (id, note, links) => {
      const a = findItem(id).attestation;
      if (a.status !== "exception") refuse(409, "not_an_exception", `this attestation is ${a.status}`);
      if (a.exception_raised_by === user) refuse(403, "self_closure", "the person who raised an exception cannot close it");
      if (!note.trim()) refuse(422, "needs_reason", "say how the control was fixed");
      if (links.length < 1) refuse(422, "needs_evidence", "attach the evidence of the fix");
      const next: Attestation = { ...a, status: "attested", exception_closed_by: user, exception_closed_at: new Date().toISOString(), closure_note: note.trim(), closure_evidence: links };
      update(next);
      return wait(next);
    },
    gaps: () => wait(data.gaps),
    report: (f) => wait({ ...data.report, filters: { regulation: f.regulation ?? null, version: f.version ?? null, status: f.status ?? null }, rows: filterRows(data.report.rows, f) }),
    exportUrl: (kind, f) => exportPath(kind, f),
  };
}
