from __future__ import annotations

import json
import logging
from typing import Any, Iterator, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from ..config import Settings
from . import agent_decision, protocol_reply
from .capability_manifest import build_manifest
from .core import emit_event, make_id
from .knowledge import learning_writeback as _learning  # learning while executing (BOSSAPP-768)
from .intent_router import IntentRouter


LOGGER = logging.getLogger(__name__)

# ── What a domain turn is asked with and answered by (AgentService.decide) ───────────────────
#: One action a domain agent may take: what it does, whether it is available, its button label.
Choice = agent_decision.Candidate
#: The pipeline's answer: an action and a confidence, or one question, or "no model".
AgentDecision = agent_decision.AgentDecision
DECIDED, CLARIFY, NO_MODEL = agent_decision.DECIDED, agent_decision.CLARIFY, agent_decision.NO_MODEL
#: What to tell a person when no model answered (names an exhausted provider when known).
no_model_reply = agent_decision.no_model_reply
#: The confidence an action needs on this project (the setting, else the default).
decision_threshold = agent_decision.threshold
#: Read tools a domain agent may call before it decides, bounded by the caller.
ReadPhase = agent_decision.ReadPhase
#: A caller's spend envelope: the one model attempt it governs, which the turn runs inside.
SpendEnvelope = agent_decision.SpendEnvelope

#: The surface a domain agent's turns are kept on: its own threads, never the chat rail's.
DOMAIN_SURFACE = "agent"


def readable_reply(reply: Any, tool_calls: Any = None) -> str:
    """The reply a person may read. A model's decision structure (the tool protocol's JSON, or
    the decision contract's), however it got this far, becomes its final answer, else an honest
    account of what was checked — never the raw JSON. THE LAST DOOR (every surface reaches this
    one function), so it is also where a reply that carried a JSON escape it never turned back
    into a real character gets cleaned up once, for all of them — see
    protocol_reply.unescape_stray_json."""
    text_reply = str(reply or "")
    structure = protocol_reply.parse(text_reply)
    if structure is None:
        return protocol_reply.unescape_stray_json(text_reply)
    final = protocol_reply.prose_of_final(structure)
    if final:
        return protocol_reply.unescape_stray_json(final)
    LOGGER.warning("a decision structure reached the reply; replaced (%s)",
                   sorted(structure)[:6])
    checked = [f"- {c.get('tool')}" + ("" if c.get("ok", True) else " (failed)")
               for c in (tool_calls or []) if isinstance(c, dict) and c.get("tool")][:12]
    return "\n".join([
        "The model returned its internal decision instead of an answer, so I have no written "
        "answer for this turn. That is a fault on my side; asking again should work.",
        *(["", "What I checked:", *checked] if checked else []),
    ])


def thread_role(connection: Connection, project_id: str, role: Optional[str]) -> str:
    """THE KEY A CONVERSATION WITH AN AGENT IS FILED UNDER — one resolution for every door.

    The project's agent by any name it goes by ("Helm", "Engineering Captain",
    "engineering_captain" → its role key, agent_identity.addressed), else what was said,
    lower-cased; '' for BOSS in general. /v1/agent/threads/ensure, the chat turn and every
    other caller of start_or_load_thread go through it, so the thread the drawer opens is the
    thread the reply lands in."""
    raw = (role or "").strip()
    if not raw:
        return ""
    from . import agent_identity

    try:
        if hasattr(connection, "begin_nested"):
            with connection.begin_nested():
                speaker = agent_identity.addressed(connection, project_id, raw)
        else:
            speaker = agent_identity.addressed(connection, project_id, raw)
    except Exception:  # noqa: BLE001 — no roster to resolve against: the name as said
        return raw.lower()
    if speaker.get("addressed"):
        return str(speaker.get("agent_role") or "").strip().lower() or raw.lower()
    return raw.lower()


class AgentThreadNotFoundError(ValueError):
    pass


class AgentThreadOwnershipError(ValueError):
    pass


class AgentService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.router = IntentRouter(settings)

    def start_or_load_thread(
        self,
        connection: Connection,
        *,
        project_id: str,
        actor: str,
        thread_id: Optional[str] = None,
        surface: str = "chat",
        external_ref: Optional[str] = None,
        agent_role: str = "",
        new_thread: bool = False,
    ) -> dict[str, Any]:
        # WHOSE CONVERSATION. The key was (project, surface, external_ref) and nothing else, so
        # asking the Program Manager and then asking QA on the same task resolved to ONE thread
        # and the second agent read the first's turns as its own. Normalised the same way the
        # role is matched everywhere else, or "QA" and "qa" would be two conversations.
        #
        # AND RESOLVED THE SAME WAY BY EVERY DOOR (thread_role). The drawer asked
        # /threads/ensure for "helm" and got a "helm" thread; the turn resolved "helm" to the
        # captain's key and opened ANOTHER — so the reply landed in a thread the drawer never
        # opened, and it reopened empty. One resolution, here, for ensure, the turn and every
        # other caller; `alias` is what the caller said, so a conversation stored under it
        # before this fix is still found (`_find_role_thread` prefers the one with messages).
        alias = (agent_role or "").strip().lower()
        agent_role = thread_role(connection, project_id, agent_role)
        # AN EXPLICIT "NEW CONVERSATION" (the Metatron /new, and whatever asks for one).
        #
        # The key above is (project, actor, surface, role) — the verified principal under
        # identity enforcement, so changing BOSS_ACTOR cannot fork a thread any more (it never
        # reaches here: identity_guard._bind_actor overwrites the claimed actor with the
        # principal before this runs). That keying is right for IDENTITY; it left no way to
        # start over on purpose. `new_thread` is that way: skip every lookup below — including
        # a passed `thread_id`, which would otherwise just continue what this was supposed to
        # replace — and fall through to a fresh INSERT. A shared task thread's unique slot
        # (project, surface, external_ref, agent_role) has to be freed first or the insert
        # fails; a private thread needs nothing freed, because the lookup that would have
        # found it is the thing being skipped, and the new row's later `updated_at` makes it
        # the one found next time.
        if new_thread and external_ref:
            connection.execute(
                text(
                    """
                    UPDATE agent_threads
                    SET external_ref = external_ref || '#new-' || id,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = :project_id AND surface = :surface
                      AND external_ref = :external_ref AND agent_role = :agent_role
                      AND status = 'active'
                    """
                ),
                {"project_id": project_id, "surface": surface,
                 "external_ref": external_ref, "agent_role": agent_role},
            )
        if thread_id and not new_thread:
            row = connection.execute(
                text(
                    """
                    SELECT id, project_id, actor, surface, external_ref, status,
                           agent_role, pending_plan_id, pending_plan_summary,
                           created_at, updated_at
                    FROM agent_threads WHERE id = :id
                    """
                ),
                {"id": thread_id},
            ).mappings().first()
            if row is None:
                raise AgentThreadNotFoundError("Agent thread not found.")
            # A task thread (external_ref set) is SHARED — any authorized project actor may use it
            # (the endpoint already checked agent_chat). Only a private general thread is actor-owned.
            if row["project_id"] != project_id or (row["actor"] != actor and not row["external_ref"]):
                raise AgentThreadOwnershipError(
                    "Agent thread belongs to a different project or actor."
                )
            if row["status"] != "active":
                raise AgentThreadOwnershipError("Agent thread is closed.")
            # A THREAD BELONGS TO THE AGENT THAT HAS BEEN SPEAKING IN IT — so asking a
            # DIFFERENT agent falls through to that agent's own thread rather than reading
            # this one's history.
            #
            # IT MUST NOT REFUSE. The first version raised here, and the console does exactly
            # what it forbade: it holds one thread id for the dock and switches the role
            # beside it, so picking "Program Manager" on an open conversation answered "this
            # thread belongs to the general agent" and the operator could not ask anything at
            # all. Separation is about whose history is READ, and starting a fresh thread for
            # the new agent achieves it completely — refusing achieves it by making the
            # feature unusable.
            # ...AND TO THE THING IT IS ABOUT. A held thread id is reused only when it is the
            # conversation this turn is scoped to. In boss-1 the dock held a role thread while
            # the turn was about a Preview step; answering in the held thread would have read
            # `role:Qa` as the subject and dropped the step entirely. A different scope falls
            # through to that scope's own thread — the same rule as a different role.
            same_scope = not external_ref or (row["external_ref"] or "") == external_ref
            if (row["agent_role"] or "") == agent_role:
                if same_scope:
                    return dict(row)

        if external_ref and not new_thread:
            row = self._find_role_thread(
                connection, project_id=project_id, surface=surface, agent_role=agent_role,
                alias=alias, external_ref=external_ref)
            if row:
                # Shared per-task thread (unique per project+surface+external_ref). Any authorized
                # project actor may post — do NOT reject on actor mismatch (that broke task chat when
                # the thread was first created by a different console actor).
                return dict(row)

        # THE CONVERSATION YOU WERE ALREADY HAVING WITH THIS AGENT.
        #
        # Without this, a caller that did not hold a thread id got a NEW thread every turn —
        # so the history was written down and never read back, which is why chat appeared to
        # persist on task threads (they carry an external_ref) and nowhere else. Keyed on who
        # is asking and who is being asked, so switching agent in the console lands in that
        # agent's own conversation rather than the previous one's.
        if not external_ref and not new_thread:
            row = self._find_role_thread(
                connection, project_id=project_id, surface=surface, agent_role=agent_role,
                alias=alias, actor=actor)
            if row:
                return dict(row)

        new_id = make_id("athr")
        params = {
            "id": new_id,
            "project_id": project_id,
            "actor": actor,
            "surface": surface,
            "external_ref": external_ref,
            "agent_role": agent_role,
        }
        # A SHARED THREAD THAT ALREADY EXISTS IS USED, NEVER A CRASH.
        #
        # An existing install's database kept the old 3-column unique index on (project, surface,
        # external_ref) — `CREATE INDEX IF NOT EXISTS` never redefines one (db._converge_indexes
        # now does) — so the lookup above, keyed on the agent too, found nothing, this INSERT hit
        # the stale index, and "Ask Program Manager" failed on every turn with a raw
        # UniqueViolation. Two first turns racing on one subject end the same way. Inside a
        # savepoint so the refusal does not abort the caller's transaction; then the thread the
        # index says exists is read back and used.
        try:
            with connection.begin_nested():
                row = self._insert_thread(connection, params)
        except IntegrityError:
            if not external_ref:
                raise
            row = self._existing_shared_thread(connection, project_id=project_id,
                                               surface=surface, external_ref=external_ref,
                                               agent_role=agent_role)
            if row is None:
                raise
            if (row["agent_role"] or "") != agent_role:
                LOGGER.warning(
                    "agent_threads: a unique index refused %s's own thread on %s/%s; using %s. "
                    "The index predates agent_role in its key — ensure_schema rebuilds it.",
                    agent_role or "the general agent", surface, external_ref, row["id"])
            return dict(row)
        emit_event(
            connection,
            project_id,
            "agent.thread_started",
            actor,
            "agent_thread",
            new_id,
            {"surface": surface, "external_ref": external_ref},
        )
        return dict(row)

    @staticmethod
    def _find_role_thread(connection: Connection, *, project_id: str, surface: str,
                          agent_role: str, alias: str, external_ref: Optional[str] = None,
                          actor: Optional[str] = None):
        """This agent's conversation on this subject (`external_ref`, shared) or this person's
        own (`actor`, private): under the resolved key, or under the name the caller used
        before keys were resolved alike. THE ONE WITH MESSAGES WINS — a split left an empty
        thread under one key and the real conversation under the other, and the drawer must
        open the conversation, not the empty one; then the resolved key, then the newest."""
        where = ("external_ref = :external_ref" if external_ref
                 else "actor = :actor AND external_ref IS NULL AND status = 'active'")
        return connection.execute(
            text(
                f"""
                SELECT id, project_id, actor, surface, external_ref, status,
                       agent_role, pending_plan_id, pending_plan_summary,
                       created_at, updated_at
                FROM agent_threads t
                WHERE project_id = :project_id AND surface = :surface
                  AND agent_role IN (:agent_role, :alias) AND {where}
                ORDER BY CASE WHEN EXISTS (SELECT 1 FROM agent_messages m
                                           WHERE m.thread_id = t.id) THEN 0 ELSE 1 END,
                         CASE WHEN agent_role = :agent_role THEN 0 ELSE 1 END,
                         updated_at DESC
                LIMIT 1
                """
            ),
            {"project_id": project_id, "surface": surface, "agent_role": agent_role,
             "alias": alias, "external_ref": external_ref, "actor": actor},
        ).mappings().first()

    @staticmethod
    def _existing_shared_thread(connection: Connection, *, project_id: str, surface: str,
                                external_ref: str, agent_role: str):
        """The thread a unique violation says is already there: this agent's own (a race), else
        the one a stale 3-column index keys on (project, surface, external_ref) — the only
        conversation that index allows on this subject."""
        select = """
            SELECT id, project_id, actor, surface, external_ref, status,
                   agent_role, pending_plan_id, pending_plan_summary,
                   created_at, updated_at
            FROM agent_threads
            WHERE project_id = :project_id AND surface = :surface
              AND external_ref = :external_ref {extra}
            ORDER BY updated_at DESC
            LIMIT 1
        """
        keys = {"project_id": project_id, "surface": surface, "external_ref": external_ref}
        row = connection.execute(
            text(select.format(extra="AND agent_role = :agent_role")),
            {**keys, "agent_role": agent_role},
        ).mappings().first()
        if row is None:
            row = connection.execute(text(select.format(extra="")), keys).mappings().first()
        return row

    @staticmethod
    def _insert_thread(connection: Connection, params: dict[str, Any]):
        return connection.execute(
            text(
                """
                INSERT INTO agent_threads (
                    id, project_id, actor, surface, external_ref, agent_role
                )
                VALUES (:id, :project_id, :actor, :surface, :external_ref, :agent_role)
                RETURNING id, project_id, actor, surface, external_ref, status,
                          agent_role, pending_plan_id, pending_plan_summary,
                          created_at, updated_at
                """
            ),
            params,
        ).mappings().one()

    def append_message(
        self,
        connection: Connection,
        *,
        thread_id: str,
        role: str,
        content: str,
        tool_calls: Optional[list[dict[str, Any]]] = None,
        actions: Optional[list[dict[str, Any]]] = None,
        #: The buttons this reply put above itself. Not writes that ran — offers, which is
        #: why they are not in `actions`. Stored so reopening the thread restores them.
        proposed_actions: Optional[list[dict[str, Any]]] = None,
        #: The ONE resume a turn that stopped short offers ("Keep waiting", "Continue") --
        #: RouterTurn.next_steps. Stored for the same reason as `proposed_actions`: a fresh
        #: process or a reloaded console has no memory of the live HTTP response, only the
        #: thread, and the offer must still be there to press.
        next_steps: Optional[list[dict[str, Any]]] = None,
        #: WHICH AGENT SAID IT. Recorded nowhere before, so an existing thread could not be
        #: sorted out after the fact — "assistant" says a machine spoke, not which one.
        agent_role: str = "",
    ) -> dict[str, Any]:
        row = connection.execute(
            text(
                """
                INSERT INTO agent_messages (
                    id, thread_id, role, content, tool_calls, actions, proposed_actions,
                    next_steps, agent_role, created_at
                )
                VALUES (
                    :id, :thread_id, :role, :content,
                    CAST(:tool_calls AS JSONB), CAST(:actions AS JSONB),
                    CAST(:proposed AS JSONB), CAST(:next_steps AS JSONB), :agent_role,
                    -- WHEN IT WAS SAID, not when its transaction began: a turn's reply can be
                    -- written in a transaction older than lines written meanwhile (a sweep's).
                    clock_timestamp()
                )
                RETURNING id, role, content, tool_calls, actions, proposed_actions,
                          next_steps, agent_role, created_at
                """
            ),
            {
                "id": make_id("amsg"),
                "thread_id": thread_id,
                "role": role,
                "content": content,
                "tool_calls": json.dumps(tool_calls or []),
                "actions": json.dumps(actions or []),
                "proposed": json.dumps(proposed_actions or []),
                "next_steps": json.dumps(next_steps or []),
                "agent_role": (agent_role or "").strip().lower(),
            },
        ).mappings().one()
        connection.execute(
            text("UPDATE agent_threads SET updated_at = now() WHERE id = :id"),
            {"id": thread_id},
        )
        return self._serialize_message(row)

    @staticmethod
    def _offers(raw: Any) -> list[dict[str, Any]]:
        """`proposed_actions` comes back as a list from JSONB and as text from some drivers."""
        if isinstance(raw, str):
            raw = json.loads(raw or "[]")
        return [o for o in (raw or []) if isinstance(o, dict)]

    def record_action_outcome(
        self,
        connection: Connection,
        *,
        thread_id: str,
        action_id: str,
        tool: str,
        args: dict[str, Any],
        label: str,
        ok: bool,
        result: dict[str, Any],
        error: str,
    ) -> None:
        """Write a pressed button into the conversation, and spend the offer.

        THE BUTTON WAS A DEAD END, AND THIS IS WHY THE AGENT LOOPED.
        ------------------------------------------------------------
        `/v1/engine/agent/action` ran the tool, emitted an event, returned the result — and
        never touched the thread. Every trace of the press lived in React state:

          * Refresh the page and the offers came back, all of them, because the stored
            assistant message still carried its `proposed_actions` untouched. An operator who
            had already published a workflow was shown the same four buttons again.
          * Worse, the NEXT TURN read that same untouched history. The model saw itself offer
            an action and saw no outcome of any kind, concluded the operator had not chosen
            yet, and offered it again. Ten times, if asked ten times.

        The earlier repair loop only fed FAILURES back, from the client. A success was still
        invisible, which is the case the operator actually hit: the write succeeded and the
        agent had no idea, so it proposed it again.

        So the outcome becomes a real message — durable, in the transcript the model reads —
        and the offer is struck from the message that made it.
        """
        payload = {k: v for k, v in (result or {}).items() if k not in ("ok", "tool")}
        detail = json.dumps(payload, default=str)[:600] if payload else ""
        # Addressed to the model as much as to the operator: the next turn reads this and must
        # not re-offer what it says already happened.
        content = (
            f"✓ The operator pressed **{label or tool}**, and `{tool}` ran and SUCCEEDED."
            + (f"\n\nIt returned:\n\n```json\n{detail}\n```" if detail else "")
            + "\n\nThis is done. Do not offer it again — say what changed and what is next."
            if ok else
            f"⚠ The operator pressed **{label or tool}**, and `{tool}` FAILED.\n\n"
            f"```\n{error or 'it returned no error text'}\n```\n\n"
            "Read that error literally, fix the arguments, and offer a CORRECTED action. Do "
            "not re-offer the same call unchanged."
        )
        # SPEND THE OFFER WHEREVER IT WAS MADE. Matched on the action id when the client sent
        # one, and on the tool name otherwise, so an older console that does not send an id
        # still stops replaying its buttons.
        def _spend(offers: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [
                o for o in offers
                if not (str(o.get("id") or "") == action_id
                        or (not action_id and str(o.get("tool") or "") == tool))
            ]

        rows = connection.execute(
            text(
                "SELECT id, proposed_actions FROM agent_messages "
                " WHERE thread_id = :t "
                "   AND jsonb_array_length(COALESCE(proposed_actions, '[]'::jsonb)) > 0 "
                " ORDER BY created_at DESC, id DESC"
            ),
            {"t": thread_id},
        ).mappings().all()

        # THE THREE BUTTONS YOU DID NOT PRESS MUST SURVIVE THE ONE YOU DID.
        #
        # The console renders offers from the NEWEST assistant message only — older ones are
        # treated as answered by the turns after them. So appending this outcome with no
        # offers would silently retire every sibling offer as well: press "publish v3" and the
        # two unrelated cleanup buttons disappear, which is a second way for a press to look
        # like it broke something.
        survivors = _spend(self._offers(rows[0]["proposed_actions"]) if rows else [])

        outcome = self.append_message(
            connection, thread_id=thread_id, role="assistant", content=content,
            tool_calls=[{"tool": tool, "args": args or {}, "ok": ok, "error": error or ""}],
            # `kind` AS WELL AS `tool`, because both names are already in the table and the
            # console read only the first: a row written here — {id, tool, ok} — made the
            # transcript throw on `a.kind.replaceAll(...)` and took the whole page down with
            # it. The console no longer depends on either being present; writing both stops
            # the two shapes from drifting further apart.
            actions=[{"id": action_id, "tool": tool, "kind": tool, "ok": ok}],
            proposed_actions=survivors,
        )
        # What the press used of the graph (a learning it recorded that cites one) is named by
        # this outcome, the message of the conversation it happened in.
        from .knowledge.learning_conversations import stamp_message

        stamp_message(connection, thread_id=thread_id, message_id=(outcome or {}).get("id"))
        for row in rows:
            offers = self._offers(row["proposed_actions"])
            kept = _spend(offers)
            if len(kept) != len(offers):
                connection.execute(
                    text("UPDATE agent_messages SET proposed_actions = CAST(:p AS JSONB) "
                         " WHERE id = :id"),
                    {"p": json.dumps(kept), "id": row["id"]},
                )

    def list_messages(
        self, connection: Connection, thread_id: str
    ) -> list[dict[str, Any]]:
        rows = connection.execute(
            text(
                """
                SELECT id, role, content, tool_calls, actions, proposed_actions,
                       next_steps, agent_role, created_at, proposal, citations
                FROM agent_messages
                WHERE thread_id = :thread_id
                -- A TURN'S ROWS SHARE ONE TIMESTAMP, SO THE TIEBREAK DECIDES THE TRANSCRIPT.
                --
                -- The question and its answer are written in the same transaction, and
                -- Postgres now() is TRANSACTION START time — so created_at is identical for
                -- both, every time. The tiebreak was `id`, a random hex, which meant the order
                -- of a chat was decided by chance: in a real thread, four of five answers
                -- sorted ABOVE the question they answered, so the operator saw their follow-up
                -- appear before the previous reply.
                --
                -- Ordering by role within a timestamp is deterministic and matches how a turn
                -- actually happens: the question, then any tool work, then the reply. This
                -- also repairs threads already stored.
                ORDER BY created_at,
                         CASE role WHEN 'user' THEN 0
                                   WHEN 'tool' THEN 1
                                   WHEN 'assistant' THEN 2
                                   ELSE 3 END,
                         id
                """
            ),
            {"thread_id": thread_id},
        ).mappings().all()
        # NAMES ONLY, and in one query. A restored thread has to show that a file was sent —
        # otherwise "Look at what I've attached." hangs over nothing and no reader can tell
        # whether it arrived — but the DATA is hundreds of kilobytes per image and no reader of
        # a transcript needs it. It is fetched only when a turn actually uses it.
        files: dict[str, list[dict[str, Any]]] = {}
        for row in connection.execute(
            text("SELECT message_id, name, kind FROM agent_attachments "
                 "WHERE thread_id = :thread_id ORDER BY created_at"),
            {"thread_id": thread_id},
        ).mappings().all():
            files.setdefault(str(row["message_id"]), []).append(
                {"name": row["name"], "kind": row["kind"]})
        out: list[dict[str, Any]] = []
        for row in rows:
            message = self._serialize_message(row)
            attached = files.get(str(message["id"]))
            if attached:
                message["attachments"] = attached
            out.append(message)
        return out

    def clear_thread(
        self,
        connection: Connection,
        *,
        project_id: str,
        actor: str,
        thread_id: str,
    ) -> dict[str, Any]:
        """Start this conversation again, without destroying the one that was there.

        "Clear all" on a role's chat, bounded to that role. It acts on ONE thread id, so it
        cannot reach another agent's conversation by construction — there is no wildcard here
        to get wrong.

        ARCHIVED, NOT DELETED. The thread is closed and its `external_ref` is stamped with its
        own id, which is what actually does the work: the ref is the find-or-create key
        (`role:Engineering Captain`), and freeing it is what lets the next message open a clean
        thread. The messages stay exactly where they were and remain readable by id, so a chat
        cleared by mistake is a lookup rather than a loss.
        """
        row = connection.execute(
            text(
                """
                SELECT id, project_id, actor, external_ref, status
                FROM agent_threads WHERE id = :id FOR UPDATE
                """
            ),
            {"id": thread_id},
        ).mappings().first()
        if row is None:
            raise AgentThreadNotFoundError(f"no thread {thread_id}")
        if row["project_id"] != project_id:
            # The same fence every other thread operation uses: a console actor authorised for
            # one project must not be able to clear another's conversation.
            raise AgentThreadOwnershipError("that conversation belongs to another project")
        if not row["external_ref"] and row["actor"] != actor:
            raise AgentThreadOwnershipError("that conversation belongs to another actor")

        ref = row["external_ref"]
        connection.execute(
            text(
                """
                UPDATE agent_threads
                SET status = 'closed',
                    -- CAST, because psycopg 3 will not infer a bare parameter's type inside a
                    -- CASE: "could not determine data type of parameter $1". Prod runs psycopg
                    -- 3 and this laptop runs psycopg2, which infers happily — so the statement
                    -- passed every local test and 500'd on the first real click.
                    external_ref = CASE WHEN CAST(:ref AS TEXT) IS NULL THEN NULL
                                        ELSE CAST(:ref AS TEXT) || '#cleared-' || id END,
                    updated_at = now()
                WHERE id = :id
                """
            ),
            {"id": thread_id, "ref": ref},
        )
        emit_event(
            connection, project_id, "agent.thread_archived", actor,
            "agent_thread", thread_id, {"previous_external_ref": ref},
        )
        return {"ok": True, "thread_id": thread_id, "was": ref,
                "note": "closed and archived — the messages are kept, and the next one starts "
                        "a fresh conversation"}


    def list_threads(
        self,
        connection: Connection,
        *,
        project_id: str,
        actor: str,
        since_days: int = 7,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        """Recent chat threads for a project+actor (default last 7 days), newest
        first, each with a title (first user message) and message count — for the
        console's conversation history + resume."""
        rows = connection.execute(
            text(
                """
                SELECT t.id, t.status, t.external_ref, t.agent_role, t.created_at, t.updated_at,
                       (SELECT m.content FROM agent_messages m
                          WHERE m.thread_id = t.id AND m.role = 'user'
                          ORDER BY m.created_at, m.id LIMIT 1) AS first_user,
                       (SELECT count(*) FROM agent_messages m
                          WHERE m.thread_id = t.id) AS message_count
                FROM agent_threads t
                WHERE t.project_id = :p AND t.surface = 'chat'
                  -- A cleared conversation is closed, and closed means gone from the list.
                  -- Without this, clearing a GENERAL chat archived it correctly and left it
                  -- sitting in the rail — the operator presses Clear and the conversation is
                  -- still there, which reads as the button having done nothing. (A cleared
                  -- ROLE chat disappears either way, because its find-or-create key is
                  -- stamped, so this gap was invisible on the surface it was built for.)
                  AND t.status <> 'closed'
                  -- Task threads (external_ref set) are SHARED per task -> visible to every project
                  -- actor; general threads (no external_ref) stay private to their actor.
                  AND (t.actor = :a OR t.external_ref IS NOT NULL)
                  AND t.updated_at >= now() - make_interval(days => :days)
                ORDER BY t.updated_at DESC
                LIMIT :limit
                """
            ),
            {"p": project_id, "a": actor, "days": int(since_days), "limit": int(limit)},
        ).mappings().all()
        threads: list[dict[str, Any]] = []
        for r in rows:
            first = (r["first_user"] or "").strip()
            title = first.splitlines()[0][:80] if first else "New conversation"
            threads.append(
                {
                    "thread_id": r["id"],
                    "external_ref": r["external_ref"],
                    # Which agent this conversation is with. A subject has one thread PER
                    # agent, and the console must open the one the turn will land in.
                    "agent_role": r["agent_role"] or "",
                    "title": title or "New conversation",
                    "message_count": int(r["message_count"] or 0),
                    "status": r["status"],
                    "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                    "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
                }
            )
        return threads

    def record_turn(
        self,
        connection: Connection,
        *,
        project_id: str,
        actor: str,
        thread_id: str,
        action_count: int,
        pending_plan_id: Optional[str],
    ) -> None:
        emit_event(
            connection,
            project_id,
            "agent.turn_completed",
            actor,
            "agent_thread",
            thread_id,
            {
                "action_count": action_count,
                "pending_plan_id": pending_plan_id,
            },
        )

    def decide(
        self,
        connection: Optional[Connection],
        *,
        project_id: str,
        actor: str,
        message: str,
        choices: list[Any],
        situation: str,
        #: The record this turn is about (`incident:inc_…`, `alert:alr_…`, `decision:dec_…`):
        #: the thread the domain agent's turns on it are kept on, so its next turn reads them.
        external_ref: str,
        #: The workforce member taking the turn (`sre`), when the project has one.
        role: Optional[str] = None,
        #: How the decision names the agent ("the SRE, BOSS's on-call agent").
        agent: Optional[str] = None,
        context: Optional[dict[str, Any]] = None,
        hints: list[str] | tuple[str, ...] = (),
        #: The receipt / routing ref; defaults to `external_ref`.
        ref: Optional[str] = None,
        adapter: Any = None,
        decider: Any = None,
        min_confidence: Optional[float] = None,
        #: THE STRUCTURED DECISION (agent_decision.decide): the caller's own rules for it,
        #: `check(answer, corpus) -> refusal` (one re-ask on refusal), a bounded read phase
        #: (ReadPhase) and the caller's spend envelope (SpendEnvelope, one attempt). The
        #: choices may carry argument schemas (`Choice(arguments=…)`); the decision then
        #: returns them validated, in `arguments`.
        brief: str = "",
        check: Any = None,
        read: Optional["ReadPhase"] = None,
        envelope: Optional["SpendEnvelope"] = None,
        context_limit: int = 9000,
    ) -> "AgentDecision":
        """A DOMAIN AGENT'S TURN THROUGH THE ONE PIPELINE (BOSSAPP-759).

        The turn for an agent whose actions are its domain's (an alert's triage, a reply to a
        decision, a GitHub issue, a root cause), not the console's catalogue. The caller hands
        over what the decision needs — the candidates, the record, BOSS's pattern guesses as
        hints — and the router's one decision (`IntentRouter.decide_among`) chooses. The turn is
        kept on the record's own thread (surface `agent`, never the chat rail), and that
        thread's earlier turns are the decision's history.

        Never raises: a thread that cannot be written is a turn without a transcript, not a
        failed decision. What the chosen action then DOES stays the caller's, under its own
        governance (approvals, step-up, budget, receipts)."""
        thread = self._domain_thread(connection, project_id=project_id, actor=actor,
                                     external_ref=external_ref, role=role)
        history: list[dict[str, Any]] = []
        if thread is not None:
            try:
                with connection.begin_nested():
                    history = self.list_messages(connection, thread["id"])
            except Exception:  # noqa: BLE001 — a turn without its history is still a turn
                LOGGER.info("domain turn: history unavailable for %s", external_ref)
        decision = self.router.decide_among(
            connection, project_id=project_id, message=message, choices=list(choices),
            situation=situation, history=history, context=context, hints=hints,
            agent=agent or role or "BOSS", ref=ref if ref is not None else external_ref,
            adapter=adapter, decider=decider, min_confidence=min_confidence, brief=brief,
            check=check, read=read, envelope=envelope, context_limit=context_limit)
        if thread is not None:
            self._record_domain_turn(connection, thread_id=thread["id"], role=role,
                                     message=message, decision=decision)
        _learning.write_back(connection, project_id=project_id, hook="agent_decide", observed={
            "chosen": decision.action if decision.decided else None, "reason": decision.reason,
            "confidence": decision.confidence, "evidence": decision.evidence, "question": message,
            "alternatives": [getattr(c, "key", c) for c in choices], "external_ref": external_ref,
            "agent_role": role})
        return decision

    def answer_stream(
        self,
        *,
        #: The agent addressed: the seat that speaks (`qa`, `pm`, a custom agent's key).
        role: str,
        #: Its prompt, composed by the one persona compiler (agent_persona.compose_agent_prompt)
        #: — the same compiler the dock, the work prompt and every panel seat use.
        system_prompt: str,
        prompt: str,
        #: The speaking agent's model, as model_routing chose it for this agent.
        adapter: Any = None,
        #: The caller's spend envelope the answer runs inside (one attempt): its pinned
        #: provider, reservation, lease, settled receipt and floor. Without one, the adapter's
        #: own governance applies (a GovernedChatAdapter passes the stream through).
        envelope: Optional["SpendEnvelope"] = None,
        mode: str = "discuss",
    ) -> Iterator[tuple[str, Any]]:
        """THE STREAMING ANSWER TURN (BOSSAPP-759): a role-addressed turn whose answer is
        streamed as the model writes it — ("chunk", text)… then ("done", (text, usage)).

        This is how one agent speaks to a person or to another agent: a talk, a plan and a room
        seat each speak through it, and round two of a room is the same turn with the earlier
        seat's reply in its prompt. A seat has ONE thing to do — answer — so there is nothing to
        decide and no decision call is spent; what a turn would choose (a plan's start card) is
        `decide`. The answer is the pipeline's (engine_agent.stream_answer). `discuss` is the
        only mode it runs: a streamed answer has no tools and writes nothing, which is the
        talk's rule (agent_converse.TALK_CANNOT_ACT)."""
        if mode != "discuss":
            raise ValueError("a streamed answer runs no tools: its mode is discuss")
        if not str(role or "").strip():
            raise ValueError("a streamed answer is a turn addressed to an agent")
        from ..agent.engine_agent import stream_answer

        def produce(pinned: Any) -> Any:
            return stream_answer(pinned, prompt=prompt, system_prompt=system_prompt)

        if envelope is not None:
            yield from envelope.run(produce, prompt=prompt, system_prompt=system_prompt)
            return
        if adapter is None:
            raise ValueError("a streamed answer needs the speaking agent's model")
        answer = produce(adapter)
        chunks: list[str] = []
        usage: dict[str, Any] = {}
        try:
            for piece in answer:
                if isinstance(piece, dict):
                    usage = piece
                else:
                    chunks.append(str(piece))
                    yield "chunk", str(piece)
        finally:
            answer.close()
        yield "done", ("".join(chunks), usage)

    def _domain_thread(self, connection: Optional[Connection], *, project_id: str, actor: str,
                       external_ref: str, role: Optional[str]) -> Optional[dict[str, Any]]:
        if connection is None or not external_ref or not hasattr(connection, "begin_nested"):
            return None
        try:
            with connection.begin_nested():
                return self.start_or_load_thread(
                    connection, project_id=project_id, actor=actor or "boss",
                    surface=DOMAIN_SURFACE, external_ref=external_ref, agent_role=role or "")
        except Exception:  # noqa: BLE001 — see `decide`: the transcript is an aid
            LOGGER.info("domain turn: no thread for %s", external_ref, exc_info=True)
            return None

    def _record_domain_turn(self, connection: Connection, *, thread_id: str,
                            role: Optional[str], message: str, decision: Any) -> None:
        said = decision.to_dict()
        if decision.status == NO_MODEL and decision.refused:
            reply = f"Refused, so nothing was decided: {decision.refused}"
        elif decision.status == NO_MODEL:
            reply = "No model answered, so nothing was decided."
        elif decision.status == CLARIFY:
            reply = f"Asks: {decision.question}"
        else:
            reply = (f"{decision.action} (confidence {said['confidence']}): "
                     f"{decision.reason}").strip()
        try:
            with connection.begin_nested():
                self.append_message(connection, thread_id=thread_id, role="user",
                                    content=message.strip() or "(no message)")
                self.append_message(connection, thread_id=thread_id, role="assistant",
                                    content=reply, actions=[{"kind": "decision", **said}],
                                    agent_role=role or "")
        except Exception:  # noqa: BLE001
            LOGGER.info("domain turn: transcript not written for %s", thread_id, exc_info=True)

    def chat(
        self,
        connection: Connection,
        *,
        project_id: str,
        actor: str,
        message: str,
        thread_id: Optional[str] = None,
        confirm_plan_id: Optional[str] = None,
        surface: str = "chat",
        external_ref: Optional[str] = None,
        #: Answer as this member of the workforce, rather than as BOSS in general.
        #: See _role_identity in intent_router for what it changes.
        role: Optional[str] = None,
        #: "discuss" thinks about an idea and starts nothing; anything else operates the
        #: factory. See _one_conversation_brief in intent_router.
        mode: str = "operate",
        #: Files the operator attached to THIS message — a screenshot of the error, a log too
        #: long to paste. Each is {name, media_type, kind, data}.
        attachments: Optional[list[dict[str, Any]]] = None,
        #: "investigate" asks for the full tool loop on a question about a record — the dock's
        #: "Investigate further" / "Do the fix". Otherwise such a question is answered first in
        #: one call from the record (subject_answer.py).
        depth: Optional[str] = None,
        #: WHAT THE DOCK WAS OPENED ABOUT — {act_id} or {workflow_run_id, step_id}. The turn is
        #: signed as work under it, so "Ask about this" shows up in that work's chain.
        context: Optional[dict[str, Any]] = None,
        #: AN EXPLICIT "start over" (console's clear, Metatron's /new or --new): a fresh
        #: thread for this same project+actor+surface+role, ignoring any held `thread_id`.
        new_thread: bool = False,
    ) -> dict[str, Any]:
        """THE ONE AGENT TURN on a connection the caller holds (the CLI, wakeups): `open_turn`
        then `answer_turn` in the caller's transaction. The API's turn is `chat_durably`, the
        same two steps with the question committed before the answer starts."""
        opened = self.open_turn(
            connection, project_id=project_id, actor=actor, message=message,
            thread_id=thread_id, confirm_plan_id=confirm_plan_id, surface=surface,
            external_ref=external_ref, role=role, attachments=attachments,
            new_thread=new_thread)
        return self.answer_turn(connection, opened, confirm_plan_id=confirm_plan_id,
                                mode=mode, depth=depth, context=context)

    def chat_durably(self, engine: Any, *, background: bool = False,
                     on_started: Any = None, idempotency_key: Optional[str] = None,
                     **turn: Any) -> dict[str, Any]:
        """THE ONE AGENT TURN, kept whatever happens to its answer (services/chat_turns.py).

        1. The operator's message and the turn's record are committed before any model call —
           a failure, a restart or an idle-in-transaction timeout can no longer roll the
           question back (the console's "It has not been dropped" is now true).
        2. The answer runs on a connection that commits at every step, never holding a
           transaction while a model thinks.
        3. The reply lands with the turn marked done; a failure marks it failed in words, and
           re-raises for a caller that waited.

        `background` returns {thread_id, turn_id, status: "running"} at once and answers on a
        daemon thread (the console polls GET /v1/agent/turns/{turn_id}, and a reloaded console
        finds the running turn on the thread). Otherwise it waits and returns the turn's
        response, as `chat` does, with its `turn_id`."""
        import contextvars
        import threading

        from ..db import begin
        from . import chat_turns

        answer_keys = ("confirm_plan_id", "mode", "depth", "context")
        open_args = {k: v for k, v in turn.items() if k not in ("mode", "depth", "context")}
        answer_args = {k: turn[k] for k in answer_keys if k in turn}
        key = (idempotency_key or "").strip()[:200] or None

        def already() -> Optional[dict[str, Any]]:
            # THE SAME KEY IS THE SAME TURN: a resent request (a retry after a dropped
            # response, a double press) gets the turn it already started — never a second
            # message, never a second answer.
            if not key:
                return None
            with begin(engine) as c:
                seen = chat_turns.by_key(c, project_id=turn["project_id"], actor=turn["actor"],
                                         key=key)
            if seen is None:
                return None
            if seen["status"] == "done" and seen.get("result"):
                return seen["result"]            # finished: its reply, whatever was asked
            return {"thread_id": seen["thread_id"], "turn_id": seen["turn_id"],
                    "status": seen["status"], "replayed": True}

        seen = already()
        if seen is not None:
            return seen
        try:
            with begin(engine) as connection:
                opened = self.open_turn(connection, durable=True, client_key=key, **open_args)
        except IntegrityError:
            seen = already()                         # the same key, racing: that one won
            if seen is None:
                raise
            return seen
        if on_started is not None:
            on_started(opened)

        def run() -> dict[str, Any]:
            try:
                with chat_turns.committing_between_calls(engine, opened["turn_id"]) as connection:
                    return self.answer_turn(connection, opened, **answer_args)
            except BaseException as error:
                chat_turns.mark_failed(engine, opened["turn_id"], error)
                raise

        if not background:
            return run()

        def in_background() -> None:
            try:
                run()
            except BaseException:  # noqa: BLE001 — recorded on the turn by run(); logged here
                LOGGER.exception("chat turn %s failed in the background", opened["turn_id"])

        # The request's context (who is asking, the identity the turn acts under) goes with it.
        request_context = contextvars.copy_context()
        threading.Thread(target=request_context.run, args=(in_background,), daemon=True,
                         name=f"chat-turn-{opened['turn_id']}").start()
        return {"thread_id": opened["thread"]["id"], "turn_id": opened["turn_id"],
                "status": "running"}

    def open_turn(
        self,
        connection: Connection,
        *,
        project_id: str,
        actor: str,
        message: str,
        thread_id: Optional[str] = None,
        confirm_plan_id: Optional[str] = None,
        surface: str = "chat",
        external_ref: Optional[str] = None,
        role: Optional[str] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
        new_thread: bool = False,
        #: Write the turn's record (chat_turns) beside the message: the API's durable turn.
        durable: bool = False,
        #: The client's idempotency key for that record (chat_turns.by_key).
        client_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """The question, written: the thread it belongs to, the operator's message and files, and
        (durable) the turn's record. Nothing here calls a model."""
        # WHO IS SPOKEN TO, resolved once: the project's agent by any name it goes by ("Site
        # Reliability Engineer", "site_reliability_engineer" → `sre`), or BOSS itself. What the
        # turn records (rules, learnings, decisions) carries it as its provenance.
        from . import agent_identity

        speaker = agent_identity.addressed(connection, project_id, role)
        if role and speaker["addressed"]:
            role = speaker["agent_role"]
        # THE AGENT IS PART OF WHICH CONVERSATION THIS IS. Without it the thread resolved on
        # (project, surface, external_ref) alone, so asking a second agent about the same task
        # handed it the first one's history — and nothing on the messages could tell them
        # apart afterwards either.
        thread = self.start_or_load_thread(
            connection,
            project_id=project_id,
            actor=actor,
            thread_id=thread_id,
            surface=surface,
            external_ref=external_ref,
            agent_role=role or "",
            new_thread=new_thread,
        )
        # A HANDED-OFF CONVERSATION (AP-P7, services/handoffs.py): once an agent transferred the
        # thread with transfer_to_agent, its turns are the new agent's until it is handed on or
        # back — the same thread, the same history, another speaker.
        handed = self._handed_to(connection, thread["id"])
        if handed:
            role = handed
            speaker = agent_identity.addressed(connection, project_id, handed)
        user_content = message.strip() or f"Confirm plan {confirm_plan_id}"
        if not user_content and attachments:
            # A SCREENSHOT IS A QUESTION. Sending one with no words is the most natural thing an
            # operator does — "look at this" — and an empty message body would otherwise read as
            # a blank turn to every later reader of the thread.
            user_content = "Look at what I've attached."
        written = self.append_message(
            connection,
            thread_id=thread["id"],
            role="user",
            content=user_content,
        )
        stored = self._store_attachments(
            connection, project_id=project_id, thread_id=thread["id"],
            message_id=written["id"], attachments=attachments or [])
        turn_id = None
        if durable:
            from . import chat_turns

            turn_id = chat_turns.open_row(connection, project_id=project_id,
                                          thread_id=thread["id"], actor=actor,
                                          agent_role=role or "", user_message_id=written["id"],
                                          client_key=client_key)
        return {"project_id": project_id, "actor": actor, "thread": thread, "role": role,
                "speaker": speaker, "user_content": user_content, "written": written,
                "stored": stored, "turn_id": turn_id}

    def answer_turn(
        self,
        connection: Connection,
        opened: dict[str, Any],
        *,
        confirm_plan_id: Optional[str] = None,
        mode: str = "operate",
        depth: Optional[str] = None,
        context: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """The answer to a question `open_turn` wrote: the router's turn, the reply, its cards."""
        from . import agent_identity, chat_turns

        project_id, actor = opened["project_id"], opened["actor"]
        thread, role, speaker = opened["thread"], opened["role"], opened["speaker"]
        user_content, written, stored = opened["user_content"], opened["written"], opened["stored"]
        turn_id = opened.get("turn_id")
        messages = self.list_messages(connection, thread["id"])
        if stored:
            # ONLY ON THE NEWEST TURN. The files belong to the message the operator just sent;
            # re-attaching every image in a thread's history to every later turn is how a
            # conversation becomes unaffordable after the third screenshot.
            messages[-1] = {**messages[-1], "attachments": stored}
        # A QUESTION TO AN AGENT IS SIGNED WORK (agent_acts): one act per turn, asked by this
        # person, under whatever the dock was opened about. BOSS-in-general is not an agent and
        # signs nothing.
        act_id = self._open_chat_act(connection, project_id=project_id, actor=actor, role=role,
                                     thread_id=thread["id"], message=user_content,
                                     context=context)
        chat_turns.note_act(connection, turn_id, act_id)
        # Build exactly once for the turn. The router receives the resolved
        # object and never reaches back into the feature catalog per tool call.
        manifest = build_manifest(connection, self.settings, project_id)
        # A build or a panel this turn starts was started by this turn, for this person
        # (agent_acts.origin): its stages and seats are signed under the turn.
        from . import agent_acts

        # THE TURN'S SPEAKER, for what it records: a rule, learning or decision written in this
        # turn names the addressed agent (its name and Passport id), or "BOSS (general)" — never
        # a blank provenance (knowledge/learning_writeback.provenance, rules._provenance) — and
        # what a knowledge tool returns is "consulted" in this conversation, by that agent
        # (agent_identity.speaking: the same context a press of this thread's buttons carries).
        with agent_identity.speaking(speaker, thread_id=thread["id"], act_id=act_id, question=user_content):
            with agent_acts.origin(act_id=act_id, actor=actor):
                turn = self.router.route_turn(
                    connection,
                    project_id=project_id,
                    actor=actor,
                    messages=([{"role": "user", "content": user_content}]
                              if mode == "connected_action" else messages),
                    manifest=manifest,
                    confirm_plan_id=confirm_plan_id,
                    pending_plan_id=thread.get("pending_plan_id"),
                    # A task-scoped thread carries its task_id -> the router builds ON that
                    # task's existing app branch (extend the PR) instead of a fresh build on main.
                    external_ref=thread.get("external_ref"),
                    role=role,
                    mode=mode,
                    # So the turn can report what it is doing while it does it. See
                    # agent_progress: a chat turn is one HTTP request, and an investigation that
                    # now runs six or more lookups would otherwise be two minutes of a pulsing dot.
                    thread_id=thread["id"],
                    depth=depth,
                )
        # THE LAST DOOR BEFORE A PERSON READS IT, for every surface (console, Metatron, API,
        # wakeups): a decision structure is never the reply (protocol_reply.py).
        turn.reply = readable_reply(turn.reply, turn.tool_calls)
        assistant = self.append_message(
            connection,
            thread_id=thread["id"],
            role="assistant",
            content=turn.reply,
            tool_calls=turn.tool_calls,
            actions=turn.actions,
            proposed_actions=getattr(turn, "proposed_actions", []) or [],
            next_steps=getattr(turn, "next_steps", []) or [],
            agent_role=role or "",
        )
        cited = self._close_chat_act(connection, project_id=project_id, act_id=act_id,
                                     message_ids=[written["id"], assistant["id"]],
                                     reply=turn.reply)
        # WHAT THE ANSWER CARRIES BESIDES ITS WORDS (turn_cards): the "New work" card and the
        # PR / run / file / doc chips — derived from this turn's own offers, decision and reply,
        # for every surface and every engine; stored with the message so a reopened thread
        # shows them too.
        cards = self._turn_cards(connection, project_id=project_id, turn=turn,
                                 message=user_content, message_id=assistant["id"])
        assistant = {**assistant, **cards}
        # What the turn used of the graph, named by the message that answered; what the reply
        # cites ([L:…] / [R:…]) is "cited" (knowledge/learning_conversations.turn_done).
        from .knowledge.learning_conversations import turn_done

        turn_done(connection, project_id=project_id, thread_id=thread["id"], act_id=act_id,
                  message_id=assistant["id"], reply=turn.reply, tool_calls=turn.tool_calls,
                  agent_role=speaker["agent_role"])

        # THE BUILD CONVERSATION (build_conversation.after_agent_turn): a turn the build's
        # conversation asked lands there; an Ask BOSS turn about a running build is posted there
        # too, so everyone watching the build sees it and the answer links to it.
        in_build = self._into_build_conversation(
            connection, project_id=project_id, actor=actor,
            external_ref=thread.get("external_ref"), context=context, question=user_content,
            reply=turn.reply)
        pending = turn.pending_confirmation
        # A dispatched OR explicitly dismissed plan clears the thread's pending state (a dismissed
        # plan must not keep jamming every future message with "confirm the pending plan").
        dispatched = any(action.get("kind") in ("plan_dispatched", "plan_dismissed")
                         for action in turn.actions)
        if pending:
            connection.execute(
                text(
                    """
                    UPDATE agent_threads
                    SET pending_plan_id = :plan_id,
                        pending_plan_summary = CAST(:summary AS JSONB),
                        updated_at = now()
                    WHERE id = :id
                    """
                ),
                {
                    "id": thread["id"],
                    "plan_id": pending["plan_id"],
                    "summary": json.dumps(pending),
                },
            )
        elif dispatched:
            connection.execute(
                text(
                    """
                    UPDATE agent_threads
                    SET pending_plan_id = NULL, pending_plan_summary = NULL,
                        updated_at = now()
                    WHERE id = :id
                    """
                ),
                {"id": thread["id"]},
            )

        active_pending_id = pending["plan_id"] if pending else (
            None if dispatched else thread.get("pending_plan_id")
        )
        self.record_turn(
            connection,
            project_id=project_id,
            actor=actor,
            thread_id=thread["id"],
            action_count=len(turn.actions),
            pending_plan_id=active_pending_id,
        )
        result = {
            "thread_id": thread["id"],
            # THE TURN'S RECORD (chat_turns), when it has one: what a console polls, and what a
            # console that reloaded mid-turn resumes from.
            "turn_id": turn_id,
            "reply": turn.reply,
            "actions": turn.actions,
            "pending_confirmation": pending,
            # Offers the operator can accept with one click. Nothing here has run yet.
            "proposed_actions": getattr(turn, "proposed_actions", []) or [],
            # The read trail. Collected by the router already and dropped here, which is why
            # the console could never show what an answer was based on.
            "tool_calls": getattr(turn, "tool_calls", []) or [],
            # What the dock offers under a first answer: "Investigate further", "Do the fix".
            "next_steps": getattr(turn, "next_steps", []) or [],
            "messages": [*messages, assistant],
            # The signed turn, and the agent's own work it pointed at ([act:…] in the reply).
            "act_id": act_id,
            "cited_acts": cited,
            # The typed offer to start work ("New work · …", Start / Edit / Not now) and the
            # records the reply named, as chips (turn_cards).
            "proposal": cards.get("proposal"),
            "citations": cards.get("citations") or [],
            # The running build's conversation this turn is now in ({run_id, message_id}).
            "build_conversation": in_build,
        }
        if chat_turns.mark_done(connection, turn_id, reply_message_id=assistant["id"],
                                result=result):
            # SWEPT WHILE IT WORKED: the thread already says it stopped, so the reply that did
            # come back is labelled a late answer there and here, never a silent second reply.
            late = chat_turns.LATE_PREFIX + result["reply"]
            result = {**result, "reply": late, "late": True,
                      "messages": [*messages, {**assistant, "content": late}]}
        return result

    @staticmethod
    def _into_build_conversation(connection: Connection, **kwargs: Any) -> Optional[dict[str, Any]]:
        from .build_conversation import after_agent_turn

        try:
            with connection.begin_nested():
                return after_agent_turn(connection, **kwargs)
        except Exception:  # noqa: BLE001 — the answer reaches the person whatever happens here
            LOGGER.info("build conversation: turn not recorded", exc_info=True)
            return None

    @staticmethod
    def _turn_cards(connection: Connection, *, project_id: str, turn: Any, message: str,
                    message_id: str) -> dict[str, Any]:
        from . import turn_cards

        try:
            with connection.begin_nested():
                cards = turn_cards.for_turn(
                    connection, project_id, reply=turn.reply,
                    tool_calls=getattr(turn, "tool_calls", []) or [],
                    offers=getattr(turn, "proposed_actions", []) or [],
                    decision=getattr(turn, "decision", {}) or {}, message=message,
                    message_id=message_id)
                connection.execute(
                    text("UPDATE agent_messages SET proposal = CAST(:p AS JSONB), "
                         "citations = CAST(:c AS JSONB) WHERE id = :id"),
                    {"p": json.dumps(cards["proposal"]) if cards["proposal"] else None,
                     "c": json.dumps(cards["citations"] or []), "id": message_id})
            return cards
        except Exception:  # noqa: BLE001 — the answer stands without its chips
            logging.getLogger(__name__).exception("turn cards failed")
            return {"proposal": None, "citations": []}

    def record_proposal_outcome(self, connection: Connection, *, thread_id: str,
                                message_id: str, outcome: str,
                                run_id: Optional[str] = None,
                                href: Optional[str] = None) -> dict[str, Any]:
        """Start or Not now on a "New work" card: the card remembers it (a reopened thread shows
        "Started · Open work" or nothing), the offer it came from is spent, and a start is
        written into the conversation so the next turn does not offer it again."""
        if outcome not in ("started", "dismissed"):
            raise ValueError("outcome is started or dismissed")
        row = connection.execute(text(
            "SELECT proposal FROM agent_messages WHERE id = :id AND thread_id = :t"),
            {"id": message_id, "t": thread_id}).mappings().first()
        if row is None or not row["proposal"]:
            raise LookupError("no such proposal")
        card = row["proposal"]
        if isinstance(card, str):
            card = json.loads(card or "{}")
        card = {**card, "state": outcome, **({"run_id": run_id} if run_id else {}),
                **({"href": href} if href else {})}
        connection.execute(text(
            "UPDATE agent_messages SET proposal = CAST(:p AS JSONB) WHERE id = :id"),
            {"p": json.dumps(card), "id": message_id})
        offer_id = str(card.get("offer_id") or "")
        if outcome == "started":
            self.record_action_outcome(
                connection, thread_id=thread_id, action_id=offer_id, tool="start_work",
                args=(card.get("start") or {}).get("body") or {},
                label=f"Start · {card.get('title') or 'new work'}", ok=True,
                result={"run_id": run_id, "href": href}, error="")
        elif offer_id:
            for r in connection.execute(text(
                    "SELECT id, proposed_actions FROM agent_messages WHERE thread_id = :t "
                    "AND jsonb_array_length(COALESCE(proposed_actions, '[]'::jsonb)) > 0"),
                    {"t": thread_id}).mappings().all():
                offers = self._offers(r["proposed_actions"])
                kept = [o for o in offers if str(o.get("id") or "") != offer_id]
                if len(kept) != len(offers):
                    connection.execute(text(
                        "UPDATE agent_messages SET proposed_actions = CAST(:p AS JSONB) "
                        "WHERE id = :id"), {"p": json.dumps(kept), "id": r["id"]})
        return card

    @staticmethod
    def _handed_to(connection: Connection, thread_id: str) -> Optional[str]:
        """The agent this thread was handed to, or None. A database whose schema predates the
        column answers None (a savepoint keeps the turn's transaction alive)."""
        from . import handoffs

        try:
            with connection.begin_nested():
                return handoffs.active_agent(connection, thread_id)
        except Exception:  # noqa: BLE001 — no handoff column: no handoff
            return None

    @staticmethod
    def _open_chat_act(connection: Connection, *, project_id: str, actor: str,
                       role: Optional[str], thread_id: str, message: str,
                       context: Optional[dict[str, Any]]) -> Optional[str]:
        from . import agent_acts

        role_key = agent_acts.resolve_role(role) if role else None
        if not role_key or not connection.execute(
                text("SELECT 1 FROM roles WHERE project_id = :p AND role_key = :r"),
                {"p": project_id, "r": role_key}).scalar():
            return None
        return agent_acts.quietly(
            connection, "sign a chat turn", agent_acts.open_chat_act, project_id=project_id,
            actor=actor, role_key=role_key, thread_id=thread_id, message=message,
            context=context)

    @staticmethod
    def _close_chat_act(connection: Connection, *, project_id: str, act_id: Optional[str],
                        message_ids: list[str], reply: str) -> list[str]:
        if not act_id:
            return []
        from . import agent_acts

        def close(c: Connection) -> list[str]:
            agent_acts.close_act(c, act_id, status="complete")
            c.execute(
                text("UPDATE agent_messages m SET act_id = a.act_id, fingerprint = a.fingerprint "
                     "FROM agent_acts a WHERE a.act_id = :a AND m.id = ANY(:ids)"),
                {"a": act_id, "ids": message_ids},
            )
            return agent_acts.cited_acts(c, project_id, reply)

        return agent_acts.quietly(connection, "close a chat turn", close) or []

    def _store_attachments(
        self,
        connection: Connection,
        *,
        project_id: str,
        thread_id: str,
        message_id: str,
        attachments: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Write this message's files, and hand back what the turn should carry."""
        out: list[dict[str, Any]] = []
        for item in attachments:
            data = str(item.get("data") or "")
            if not data:
                continue
            name = str(item.get("name") or "file")[:200]
            media_type = str(item.get("media_type") or "application/octet-stream")
            kind = str(item.get("kind") or ("image" if media_type.startswith("image/") else "text"))
            attachment_id = make_id("aatt")
            connection.execute(
                text(
                    """
                    INSERT INTO agent_attachments (
                        id, project_id, thread_id, message_id, name, media_type, kind,
                        data, bytes
                    ) VALUES (
                        :id, :project_id, :thread_id, :message_id, :name, :media_type, :kind,
                        :data, :bytes
                    )
                    """
                ),
                {"id": attachment_id, "project_id": project_id, "thread_id": thread_id,
                 "message_id": message_id, "name": name, "media_type": media_type,
                 "kind": kind, "data": data, "bytes": len(data)},
            )
            out.append({"id": attachment_id, "name": name, "media_type": media_type,
                        "kind": kind, "data": data})
        return out

    @staticmethod
    def _cards_of(row) -> dict[str, Any]:
        """The stored proposal and citations, when this read selected them."""
        keys = getattr(row, "keys", lambda: [])()
        out: dict[str, Any] = {}
        if "proposal" in keys:
            raw = row["proposal"]
            card = json.loads(raw) if isinstance(raw, str) else raw
            out["proposal"] = card if isinstance(card, dict) and card else None
        if "citations" in keys:
            raw = row["citations"]
            got = json.loads(raw) if isinstance(raw, str) else raw
            out["citations"] = [c for c in (got or []) if isinstance(c, dict)]
        return out

    @staticmethod
    def _serialize_message(row) -> dict[str, Any]:
        def value(key: str) -> list[dict[str, Any]]:
            raw = row[key]
            return json.loads(raw) if isinstance(raw, str) else list(raw or [])

        created_at = row["created_at"]
        return {
            "id": row["id"],
            "role": row["role"],
            "content": row["content"],
            "tool_calls": value("tool_calls"),
            "actions": value("actions"),
            "proposed_actions": value("proposed_actions"),
            "next_steps": value("next_steps"),
            **AgentService._cards_of(row),
            "created_at": created_at.isoformat()
            if hasattr(created_at, "isoformat")
            else str(created_at),
        }
