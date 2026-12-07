"""Turning a description into workflow steps, and wiring a step's inputs to where they come from.

Shared by the chat agent's `draft_workflow` tool and the console's workflow editor (Describe,
and the server twin of its Auto-wire). Nothing here publishes: `_spec_from_steps` builds a spec
from a plain list a model can produce, `wire_spec` connects inputs, and `draft_from_description`
asks the project's model for the list. Only `_ensure_steps_for_*` write — they define the
custom step a drafted step names — and only the tool calls them; the editor's draft never
writes, so it resolves those steps read-only (`_bind_named_tools`).
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any, Callable, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .._compat import services_module


def _spec_from_steps(steps: Any, args: dict, lenient: bool = False) -> Any:
    """A workflow spec from the plain list a model can actually produce.

    The runtime's spec format carries `next`, `on_failure`, binding snapshots and per-step
    approval blocks. Asking a model to emit that by hand is asking it to get a graph right in
    JSON, and the failures are silent — a mistyped `next` makes a workflow that stops after
    step one. So the model describes a SEQUENCE and this builds the graph, which is the part
    that can be got right once.
    """
    if not isinstance(steps, list) or not steps:
        return {"ok": False, "error": "steps must be a non-empty list"}
    if len(steps) > 24:
        return {"ok": False, "error": "24 steps is the most a workflow may have"}
    try:
        steps = [_normalise_step(item, lenient) for item in steps]
    except DraftRefusal as refusal:
        return {"ok": False, "error": str(refusal)}
    explicit: set[str] = set()
    for item in steps:
        if isinstance(item, dict) and str(item.get("id") or "").strip():
            tidy = re.sub(r"[^a-z0-9_]+", "_", str(item["id"]).strip().lower())
            if tidy in explicit:
                return {"ok": False,
                        "error": f"two steps are both named '{item['id']}'. Step ids must be "
                                 "unique; rename one, or leave `id` out and it is named for "
                                 "what it does."}
            explicit.add(tidy)
    # Ids are reserved up front whenever any step uses graph control flow (typed_decision,
    # parallel, join, for_each, bounded_loop) so forward references resolve cleanly.
    structured = any(
        isinstance(item, dict) and _is_structured_step(item)
        for item in steps)
    planned = _listed_step_ids(steps) if structured else []
    known_ids = {step_id for step_id in planned if step_id}
    built: list[dict[str, Any]] = []
    seen: set[str] = set(known_ids) if structured else set()
    arm_ids: set[str] = set()
    decision_ids: set[str] = set()
    # Control-flow ownership maps (BOSSAPP-1471):
    # - owned_ids: steps belonging to a parallel branch, for_each body, or bounded_loop body,
    #   which must NOT be chained onto the outer linear spine.
    # - branch_join: branch_id -> join_id (each branch ends at its join).
    # - spine_exit: parallel_id -> join_id (the spine continues from the join, not the fork).
    # - explicit_joins: join_ids that are owned by a parallel step (not chained directly on spine).
    owned_ids: set[str] = set()
    branch_join: dict[str, str] = {}
    spine_exit: dict[str, str] = {}
    explicit_joins: set[str] = set()

    def _build_inline(child_raw: Any, fallback_prefix: str, idx: int) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        try:
            norm = _normalise_step(child_raw, lenient)
        except DraftRefusal as refusal:
            return None, str(refusal)
        if isinstance(norm, str):
            norm = {"capability": norm}
        if not isinstance(norm, dict):
            return None, f"{fallback_prefix} must be an object or step id"
        cap = _draft_capability(norm)
        if not cap or cap in ("parallel", "join", "for_each", "bounded_loop"):
            return None, (
                f"{fallback_prefix} ('{norm.get('id') or '?'}') must be a work step "
                "(capability, agent=true, skill, mcp_tool, gate, wait_seconds, or run_workflow)"
            )
        cid = _clean_step_id(str(norm.get("id") or f"{fallback_prefix}_{cap}"), idx, seen)
        return _build_work_step(norm, cid, cap), None

    for index, raw in enumerate(steps):
        if isinstance(raw, str):
            raw = {"capability": raw}
        if not isinstance(raw, dict):
            return {"ok": False, "error": f"step {index + 1} is not an object"}
        if isinstance(raw.get("typed_decision"), dict):
            refusal = _typed_decision_error(raw, index, known_ids)
            if refusal:
                return {"ok": False, "error": refusal}
            step_id = planned[index]
            td_steps, targets = _build_typed_decision_steps(raw, step_id, index, seen)
            built.extend(td_steps)
            decision_ids.add(step_id)
            arm_ids.update(targets)
            continue
        if "typed_decision" in raw:
            return {"ok": False,
                    "error": f"step {index + 1} typed_decision must be an object"}
        capability = _draft_capability(raw)
        if capability == "parallel":
            cfg = raw["parallel"] if isinstance(raw.get("parallel"), dict) else raw
            step_id = planned[index]
            raw_branches = cfg.get("branches")
            if not isinstance(raw_branches, list) or len(raw_branches) < 2:
                return {"ok": False,
                        "error": f"parallel step '{step_id}' requires at least two branches"}
            branch_ids: list[str] = []
            inline_entries: list[dict[str, Any]] = []
            for b_idx, br in enumerate(raw_branches):
                if isinstance(br, str):
                    ref = _step_ref(br)
                    if not ref or ref not in known_ids:
                        return {"ok": False,
                                "error": f"parallel step '{step_id}' branch '{br}' must name a "
                                         "step in this workflow or be an inline step object"}
                    branch_ids.append(ref)
                elif isinstance(br, dict):
                    child, err = _build_inline(br, f"{step_id}_b{b_idx + 1}", index)
                    if err or child is None:
                        return {"ok": False, "error": err or "invalid parallel branch"}
                    branch_ids.append(child["id"])
                    inline_entries.append(child)
                else:
                    return {"ok": False,
                            "error": f"parallel step '{step_id}' branch {b_idx + 1} must be a "
                                     "step id or object"}
            if len(set(branch_ids)) != len(branch_ids):
                return {"ok": False,
                        "error": f"parallel step '{step_id}' branches must be distinct steps"}
            policy = str(cfg.get("success_policy") or raw.get("success_policy") or "all").strip().lower()
            if policy not in ("all", "any"):
                return {"ok": False,
                        "error": f"parallel step '{step_id}' success_policy must be 'all' or 'any'"}
            join_raw = str(cfg.get("join") or raw.get("join") or "").strip()
            join_ref = _step_ref(join_raw) if join_raw else ""
            synth_join = not (join_ref and join_ref in known_ids)
            join_id = (join_ref if not synth_join
                       else _clean_step_id(join_ref or f"{step_id}_join", index, seen))
            built.append({
                "id": step_id, "kind": "parallel", "branches": branch_ids, "join": join_id,
                "next": [], "binding": {},
            })
            built.extend(inline_entries)
            if synth_join:
                built.append({
                    "id": join_id, "kind": "join", "wait_for": list(branch_ids),
                    "success_policy": policy, "next": [], "binding": {},
                })
            explicit_joins.add(join_id)
            spine_exit[step_id] = join_id
            for bid in branch_ids:
                owned_ids.add(bid)
                branch_join[bid] = join_id
            continue
        if capability == "join":
            step_id = planned[index]
            wait_for = [_step_ref(x) for x in (raw.get("wait_for") or []) if _step_ref(x)]
            policy = str(raw.get("success_policy") or "all").strip().lower()
            if policy not in ("all", "any"):
                return {"ok": False,
                        "error": f"join step '{step_id}' success_policy must be 'all' or 'any'"}
            built.append({
                "id": step_id, "kind": "join", "wait_for": wait_for,
                "success_policy": policy, "next": [], "binding": {},
            })
            continue
        if capability == "for_each":
            cfg = raw["for_each"] if isinstance(raw.get("for_each"), dict) else raw
            step_id = planned[index]
            items = cfg.get("items")
            if items is None:
                return {"ok": False,
                        "error": f"for_each step '{step_id}' requires 'items' (a list or path "
                                 "such as input.urls or steps.<step>.output.<field>)"}
            raw_body = cfg.get("body")
            inline_body: Optional[dict[str, Any]] = None
            if isinstance(raw_body, str):
                body_id = _step_ref(raw_body)
                if not body_id or body_id not in known_ids:
                    return {"ok": False,
                            "error": f"for_each step '{step_id}' body '{raw_body}' must name a "
                                     "step in this workflow or be an inline step object"}
            elif isinstance(raw_body, dict):
                inline_body, err = _build_inline(raw_body, f"{step_id}_item", index)
                if err or inline_body is None:
                    return {"ok": False, "error": err or "invalid for_each body"}
                body_id = inline_body["id"]
            else:
                return {"ok": False,
                        "error": f"for_each step '{step_id}' requires 'body' (step id or object)"}
            fe_entry: dict[str, Any] = {
                "id": step_id, "kind": "for_each", "items": items, "body": body_id,
                "next": [], "binding": {},
            }
            if cfg.get("max_items") is not None:
                fe_entry["max_items"] = int(cfg["max_items"])
            if cfg.get("concurrency") is not None:
                fe_entry["concurrency"] = int(cfg["concurrency"])
            built.append(fe_entry)
            if inline_body is not None:
                built.append(inline_body)
            owned_ids.add(body_id)
            continue
        if capability == "bounded_loop":
            cfg = raw["bounded_loop"] if isinstance(raw.get("bounded_loop"), dict) else raw
            step_id = planned[index]
            expr = cfg.get("expression") if isinstance(cfg.get("expression"), dict) else cfg.get("until")
            if not isinstance(expr, dict) or not expr:
                return {"ok": False,
                        "error": f"bounded_loop step '{step_id}' requires an 'expression' "
                                 "(or 'until') object"}
            try:
                max_iters = int(cfg.get("max_iterations") or 3)
            except (TypeError, ValueError):
                return {"ok": False,
                        "error": f"bounded_loop step '{step_id}' max_iterations must be 1..100"}
            if max_iters < 1 or max_iters > 100:
                return {"ok": False,
                        "error": f"bounded_loop step '{step_id}' max_iterations must be 1..100"}
            on_exhausted = str(cfg.get("on_exhausted") or "block").strip().lower()
            if on_exhausted not in ("block", "continue"):
                return {"ok": False,
                        "error": f"bounded_loop step '{step_id}' on_exhausted must be "
                                 "'block' or 'continue'"}
            raw_body = cfg.get("body")
            body_items = raw_body if isinstance(raw_body, list) else ([raw_body] if raw_body is not None else [])
            if not body_items:
                return {"ok": False,
                        "error": f"bounded_loop step '{step_id}' requires 'body' (step id, "
                                 "list of step ids, or inline step object(s))"}
            body_ids: list[str] = []
            inline_bodies: list[dict[str, Any]] = []
            for b_idx, item_b in enumerate(body_items):
                if isinstance(item_b, str):
                    ref = _step_ref(item_b)
                    if not ref or ref not in known_ids:
                        return {"ok": False,
                                "error": f"bounded_loop step '{step_id}' body '{item_b}' must "
                                         "name a step in this workflow or be an inline object"}
                    body_ids.append(ref)
                elif isinstance(item_b, dict):
                    child, err = _build_inline(item_b, f"{step_id}_step{b_idx + 1}", index)
                    if err or child is None:
                        return {"ok": False, "error": err or "invalid bounded_loop body step"}
                    body_ids.append(child["id"])
                    inline_bodies.append(child)
                else:
                    return {"ok": False,
                            "error": f"bounded_loop step '{step_id}' body item must be a step id or object"}
            if len(set(body_ids)) != len(body_ids) or step_id in body_ids:
                return {"ok": False,
                        "error": f"bounded_loop step '{step_id}' body steps must be unique and "
                                 "cannot reference the loop itself"}
            built.append({
                "id": step_id, "kind": "bounded_loop",
                "body": body_ids if len(body_ids) > 1 else body_ids[0],
                "expression": expr, "max_iterations": max_iters,
                "on_exhausted": on_exhausted, "next": [], "binding": {},
            })
            built.extend(inline_bodies)
            for bid in body_ids:
                owned_ids.add(bid)
            continue
        if not capability:
            return {"ok": False, "error": (
                f"step {index + 1} ('{raw.get('id') or '?'}') says what it does in none of the "
                "ways a step can: capability=<key from list_capabilities>, agent=true with "
                "instructions, skill=<custom step key>, mcp_tool={server, tool}, gate={question}, "
                "wait_seconds, run_workflow=<key>, parallel={branches}, for_each={items, body}, "
                "or bounded_loop={body, expression, max_iterations}.")}
        if structured:
            step_id = planned[index]
        else:
            step_id = re.sub(r"[^a-z0-9_]+", "_",
                             str(raw.get("id") or capability).strip().lower()) or f"step_{index}"
            # A repeated id silently overwrites a step in the graph, so it is renamed rather than
            # refused: the operator asked for two previews and should get two.
            base = step_id
            suffix = 2
            while step_id in seen:
                step_id = f"{base}_{suffix}"
                suffix += 1
            seen.add(step_id)
        entry = _build_work_step(raw, step_id, capability)
        built.append(entry)
    # Populate wait_for on any explicit join step whose parallel block named it.
    by_id = {entry["id"]: entry for entry in built}
    for p_id, j_id in spine_exit.items():
        join_entry = by_id.get(j_id)
        par_entry = by_id.get(p_id)
        if join_entry and par_entry and not join_entry.get("wait_for"):
            join_entry["wait_for"] = list(par_entry.get("branches") or [])
    # THE CHAIN, BUILT NOT ASKED FOR. `next` is a LIST in the runtime's format; a bare string
    # is accepted by the validator and normalised, but emitting the real shape means the spec
    # the agent wrote and the spec the builder draws are byte-comparable.
    #
    # Owned steps (typed-decision arms, parallel branches & their joins, for_each bodies,
    # bounded_loop bodies) are excluded from the linear outer spine. Each parallel branch leads
    # to its join, and the spine continues from the join (`spine_exit[parallel_id]`).
    non_spine = arm_ids | owned_ids | explicit_joins
    if non_spine:
        spine = [entry for entry in built
                 if entry["id"] not in non_spine and entry.get("kind") != "condition"]
        for index, entry in enumerate(spine[:-1]):
            if entry["id"] in decision_ids:
                continue
            target_next = spine[index + 1]["id"]
            if entry["id"] in spine_exit:
                join_entry = by_id.get(spine_exit[entry["id"]])
                if join_entry is not None:
                    join_entry["next"] = [target_next]
                entry["next"] = []
            else:
                entry["next"] = [target_next]
        for entry in built:
            eid = entry["id"]
            if entry.get("kind") == "condition":
                entry["next"] = []
            elif eid in branch_join:
                entry["next"] = [branch_join[eid]]
            elif eid in owned_ids:
                entry["next"] = []
            elif eid in arm_ids and eid not in decision_ids:
                entry["next"] = []
    else:
        for index, entry in enumerate(built[:-1]):
            entry["next"] = [built[index + 1]["id"]]

    # AND THE DATA FLOW, FOR THE SAME REASON THE CHAIN IS.
    #
    # A step declares required inputs; `video_edit` needs `media_artifact_id`. Nothing wired
    # them, so a described sequence published as "step 'bookend' needs 'media_artifact_id',
    # which is not set" — and the model, told only that, had no way to know the answer was a
    # reference to the step above rather than a value it should invent. It looped.
    #
    # Asking a model to emit {"from_step": "import", "field": "media_artifact_id"} is asking it
    # to get data flow right in JSON, which is the same class of thing as getting `next` right,
    # and it is exactly as mechanical: an input is satisfied by the NEAREST EARLIER STEP that
    # produces a field of that name, and otherwise by the run's own input.
    # What the OPERATOR supplies when they start this workflow. Declared, never guessed: see
    # `_wire_inputs`.
    declared = set(_drafted_input_details(args.get("inputs"), args.get("input_details")))
    refusal = _check_bindings(built)
    if refusal:
        return {"ok": False, "error": refusal}
    _wire_inputs(built, declared)
    for entry in built:
        entry.pop("_capability", None)

    # WHAT THE OPERATOR MUST SUPPLY, WRITTEN DOWN — otherwise the start form is blank.
    #
    # `inputs` was used to decide wiring and then dropped, so a published version carried
    # `input_schema: {}` while its steps referenced `from_input`. The bindings resolved and
    # the workflow was startable only by a caller that already knew the two field names; the
    # console's start form, which renders FROM the schema, had nothing to draw.
    #
    # Found by the Program Manager agent reading its own published spec back out of the
    # database rather than trusting the tool's success reply — which is the check that was
    # missing from every earlier attempt.
    #
    # Taken from what the wiring actually BOUND, not from what was asked for: an input the
    # model listed but no step consumes is not something to put on a form.
    #
    # AND AS JSON SCHEMA, with a label and a hint per field. It was `{name: "string"}`, which the
    # start form can only render as a bare box named after a variable, and which says nothing
    # about required — so a run started without the one value every step needed was accepted,
    # and failed three steps in. Every name here is read with `from_input` by some step, so each
    # IS required; one the model marked `required: false` is offered and not demanded.
    described = _drafted_input_details(args.get("inputs"), args.get("input_details"))
    # A workflow with an AGENT step reads the run's inputs in prose (its instructions name
    # `tenant_yaml_path`), so what the model listed is the start form even where no step binds
    # it with `from_input`; dropping it left the form blank for exactly the inputs the operator
    # was meant to type. Without an agent step a listed input nothing consumes stays off the
    # form: the operator would fill in a value the run ignores.
    has_agent = any((e.get("binding") or {}).get("agent_work") for e in built)
    bound: list[str] = list(described) if has_agent else []
    array_inputs: set[str] = set()
    for entry in built:
        for value in ((entry.get("binding") or {}).get("inputs") or {}).values():
            if isinstance(value, dict) and value.get("from_input"):
                name = str(value["from_input"])
                if name not in bound:
                    bound.append(name)
        if entry.get("kind") == "for_each" and isinstance(entry.get("items"), str):
            items_path = entry["items"].strip()
            if items_path.startswith("input."):
                name = items_path.split(".", 2)[1]
                if name:
                    array_inputs.add(name)
                    if name not in bound:
                        bound.append(name)
    spec: dict[str, Any] = {"entry_step": built[0]["id"], "steps": built}
    if bound:
        properties: dict[str, Any] = {}
        for name in bound:
            said = described.get(name, {})
            prop: dict[str, Any] = {
                "type": "array" if name in array_inputs else "string",
                "title": str(said.get("title") or name.replace("_", " ").strip().capitalize()),
            }
            if said.get("description"):
                prop["description"] = str(said["description"])
            if said.get("format"):
                prop["format"] = str(said["format"])
            elif name == "instructions":
                # What an agent step is told to do is a paragraph, not a one-line box.
                prop["format"] = "textarea"
            properties[name] = prop
        spec["input_schema"] = {
            "type": "object",
            "required": [n for n in bound if described.get(n, {}).get("required", True)],
            "properties": properties,
        }
    return spec


_INPUT_KEYS = ("input", "inputs", "with", "values", "defaults", "set")
#: Every field a drafted step may carry. Anything else is refused by name, not ignored.
_STEP_KEYS = frozenset({
    "id", "capability", "kind", "type", "label", "name", "description", "captain", "approval",
    "input", "agent", "instructions", "skills", "skill", "mcp", "mcp_servers", "mcp_tool",
    "produces", "agents", "max_steps", "gate", "question", "guidance", "wait_seconds",
    "run_workflow", "workflow", "typed_decision", "state", "true_value", "on_true", "on_false",
    "default", "on_low_confidence", "routes",
    "parallel", "branches", "join", "wait_for", "success_policy",
    "for_each", "items", "body", "max_items", "concurrency",
    "bounded_loop", "expression", "until", "max_iterations", "on_exhausted"})


class DraftRefusal(ValueError):
    """A drafted step that cannot be read; the message says which step and what to change."""


#: Words a model adds to explain a step. Dropped, on the console's one-shot Describe path only.
_COMMENTARY_KEYS = ("why", "note", "notes", "rationale", "reason", "comment", "comments",
                    "explanation", "description")


def _normalise_step(raw: Any, lenient: bool = False) -> Any:
    """The one shape `_spec_from_steps` reads, from the several a model writes.

    A model told to describe a step writes what it saw in the runtime's own spec — a nested
    `binding`, `agent_work: true`, `inputs` for `input`, `deployment_target` for the target —
    and each of those was refused as "has no capability". Everything the console's builder can
    draw is accepted under the words a person would use for it, so the refusal that remains is
    one about the design, never about the spelling.
    """
    if not isinstance(raw, dict):
        return raw
    out = dict(raw)
    if lenient:
        for word in _COMMENTARY_KEYS:
            out.pop(word, None)
    binding = out.pop("binding", None)
    if isinstance(binding, dict):
        if binding.get("agent_work") and "agent" not in out:
            out["agent"] = True
        for key in ("capability", "custom_step", "skills", "mcp", "produces", "agents",
                    "max_steps"):
            if binding.get(key) and key not in out:
                out["skill" if key == "custom_step" else key] = binding[key]
        if isinstance(binding.get("inputs"), dict):
            out["_binding_inputs"] = dict(binding["inputs"])
    work = out.get("agent_work")
    if work and out.get("agent") is not True:
        out["agent"] = True
        if isinstance(work, dict):
            for key, value in work.items():
                out.setdefault(key, value)
        elif isinstance(work, str) and not out.get("instructions"):
            out["instructions"] = work
    out.pop("agent_work", None) if "agent" in out else None
    if str(out.get("kind") or out.get("type") or "").strip().lower() in _AGENT_STEP_WORDS:
        out["agent"] = True
    where = f"step '{out.get('id') or '?'}'"
    # Any of the usual words for "the values this step is given" become `input`. Two words
    # setting the same input are refused, never resolved by whichever came last.
    merged: dict[str, Any] = {}
    sources = [(key, out.pop(key, None)) for key in (*_INPUT_KEYS, "_binding_inputs")]
    for key, value in sources:
        if isinstance(value, dict):
            for name, given in value.items():
                if name in merged and merged[name] != given:
                    raise DraftRefusal(
                        f"{where} sets input '{name}' twice with different values (via "
                        f"'{key}' and another input key). Set it once, under `input`.")
                merged[name] = given
    for key in ("deployment_target", "target", "deployment_target_id"):
        target = out.pop(key, None)
        if target:
            if "target_id" in merged and merged["target_id"] != target:
                raise DraftRefusal(
                    f"{where} names a deployment target twice ('{key}' and input target_id) "
                    "with different ids. Name it once.")
            merged["target_id"] = target
    if merged:
        out["input"] = merged
    if out.get("input") is not None:
        if not isinstance(out["input"], dict):
            raise DraftRefusal(f"{where} input must be an object of {{name: value}}.")
        out["input"] = {str(k): _clean_value(v, str(k)) for k, v in out["input"].items()}
    if isinstance(out.get("typed_decision"), dict):
        if "state" not in out and isinstance(out.get("input"), dict) and "state" in out["input"]:
            out["state"] = out["input"].pop("state")
            if not out["input"]:
                out.pop("input", None)
        if "state" in out:
            out["state"] = _clean_value(out["state"], "state")
        if isinstance(out.get("routes"), dict) and "branches" not in out:
            out["branches"] = out.pop("routes")
    # An id that IS a capability name, exactly, on a step that says nothing else about what it
    # is, names that capability. Nothing else is guessed: instructions alone do not make an
    # agent step (say `agent: true`).
    if not _draft_capability(out) and str(out.get("id") or "") in \
            services_module("workflow_capabilities").CAPABILITY_KEYS \
            and not out.get("instructions"):
        out["capability"] = str(out["id"])
    unknown = sorted(k for k in out if k not in _STEP_KEYS)
    if unknown:
        raise DraftRefusal(
            f"{where} has fields a step does not take: {', '.join(unknown)}. A step takes: "
            f"{', '.join(sorted(_STEP_KEYS))}. Values a step is given (cases, url, "
            "target_id …) go under `input`: {name: value}.")
    return out


def _clean_value(value: Any, name: str) -> Any:
    """A step input as the runtime reads it. Only `{from_step, field?}` and `{from_input}` are
    bindings; every other value, a dict with a `from` key included, is a literal."""
    if isinstance(value, dict):
        if set(value) == {"from_input"} and value["from_input"]:
            return {"from_input": str(value["from_input"])}
        if value.get("from_step") and set(value) <= {"from_step", "field"}:
            return {"from_step": str(value["from_step"]).strip(),
                    "field": str(value.get("field") or name).strip()}
    return value


def _check_bindings(built: list[dict[str, Any]]) -> Optional[str]:
    """A `from_step` must name an EARLIER step of this workflow (ids compared without regard to
    case; the binding is rewritten to the exact id). "Earlier" is the order the steps are
    listed in, which is also execution order except that an arm of a typed decision runs only
    when its branch is taken. Says which step, which input, and the three ways to set it."""
    seen: dict[str, str] = {}
    for entry in built:
        step_id = str(entry.get("id"))
        inputs = (entry.get("binding") or {}).get("inputs")
        for name, value in (inputs.items() if isinstance(inputs, dict) else ()):
            if isinstance(value, dict) and value.get("from_step"):
                source = str(value["from_step"])
                if source.lower() in seen:
                    value["from_step"] = seen[source.lower()]
                    continue
                return (f"step '{step_id}' input '{name}' reads from step '{source}', which "
                        "is not an earlier step of this workflow. Earlier steps: "
                        f"{', '.join(seen.values()) or '(none)'}. Set an input with a "
                        "literal (input: {name: value}), from an earlier step "
                        "({from_step, field}), or from the operator (inputs: [name]).")
        seen[step_id.lower()] = step_id
    return None


#: Words a model uses for "let an agent work it out". All mean binding.agent_work.
_AGENT_STEP_WORDS = frozenset({"agent_work", "agent", "agent_step"})
#: Words for "stop and ask a person". All mean a `decision` step.
_GATE_WORDS = frozenset({"gate", "approval", "approval_gate", "decision", "human_approval"})
#: Words for "pause for a while". All mean a `timer` step.
_WAIT_WORDS = frozenset({"wait", "timer", "delay"})
#: Words for "run another workflow here". All mean a `subworkflow` step.
_SUBWORKFLOW_WORDS = frozenset({"run_workflow", "subworkflow"})
#: Words for structured control-flow steps (BOSSAPP-1471).
_PARALLEL_WORDS = frozenset({"parallel", "fan_out"})
_JOIN_WORDS = frozenset({"join", "fan_in"})
_FOR_EACH_WORDS = frozenset({"for_each", "foreach", "map"})
_BOUNDED_LOOP_WORDS = frozenset({"bounded_loop", "loop", "repeat"})


def _is_structured_step(raw: dict[str, Any]) -> bool:
    if isinstance(raw.get("typed_decision"), dict):
        return True
    cap = _draft_capability(raw)
    return cap in ("parallel", "join", "for_each", "bounded_loop")


def _build_work_step(raw: dict[str, Any], step_id: str, capability: str) -> dict[str, Any]:
    """Build a single non-graph step entry in the runtime's exact spec shape."""
    entry: dict[str, Any] = {"id": step_id, "kind": "capability", "next": []}
    if capability == "agent_work":
        entry["binding"] = _agent_step_binding(raw)
    elif capability == "gate":
        gate = raw.get("gate") if isinstance(raw.get("gate"), dict) else {}
        entry = {"id": step_id, "kind": "decision", "next": [], "binding": {},
                 "question": str(gate.get("question") or raw.get("question") or "").strip(),
                 "guidance": str(gate.get("guidance") or raw.get("guidance") or "").strip(),
                 # A PERSON answers a gate unless the draft names somebody else.
                 "captain": str(raw.get("captain") or "human").strip().lower()}
    elif capability == "wait":
        entry = {"id": step_id, "kind": "timer", "next": [], "binding": {},
                 "wait_seconds": int(raw.get("wait_seconds") or 3600)}
    elif capability == "run_workflow":
        entry = {"id": step_id, "kind": "subworkflow", "next": [],
                 "binding": {"workflow_version_id": ""},
                 "_workflow_key": str(raw.get("run_workflow") or raw.get("workflow")
                                      or "").strip()}
    elif capability == "mcp_tool":
        tool = raw["mcp_tool"]
        entry["binding"] = {"custom_step": "", "inputs": raw.get("input") or {}}
        entry["_mcp_tool"] = {"server": str(tool.get("server") or "").strip(),
                              "tool": str(tool.get("tool") or tool.get("name") or "").strip()}
    elif raw.get("skill") or capability == "custom":
        entry["binding"] = {"custom_step": str(raw.get("skill") or "").strip().lower(),
                            "inputs": raw.get("input") or {}}
        entry["_capability"] = capability
    else:
        entry["binding"] = {"capability": capability, "inputs": raw.get("input") or {}}
    if raw.get("captain") and entry["kind"] != "decision":
        entry["captain"] = str(raw["captain"]).strip().lower()
    mode = str(raw.get("approval") or "").strip().lower()
    if mode in ("manual", "auto") and entry["kind"] == "capability":
        entry["approval"] = {"mode": mode}
    return entry


def _draft_capability(raw: dict) -> str:
    """The capability word a sequence item maps to, or "" when it names none.

    THE SHAPES THE BUILDER CAN DRAW, so the agent can draft them too. Only built-in
    capabilities and skill-bound custom steps were expressible here, so a workflow the
    agent drafted could never leave the agent to BOSS, scope a step's skills, call an MCP
    tool, or stop for a person — and "agent_work" was refused as "not a capability".
    """
    capability = str(raw.get("capability") or raw.get("kind") or raw.get("type") or "").strip().lower()
    if isinstance(raw.get("parallel"), dict) or raw.get("branches") is not None or capability in _PARALLEL_WORDS:
        return "parallel"
    if raw.get("wait_for") is not None or capability in _JOIN_WORDS:
        return "join"
    if isinstance(raw.get("for_each"), dict) or (raw.get("items") is not None and raw.get("body") is not None) or capability in _FOR_EACH_WORDS:
        return "for_each"
    if isinstance(raw.get("bounded_loop"), dict) or (raw.get("body") is not None and (raw.get("expression") is not None or raw.get("until") is not None)) or capability in _BOUNDED_LOOP_WORDS:
        return "bounded_loop"
    if raw.get("agent") is True or capability in _AGENT_STEP_WORDS:
        return "agent_work"
    if isinstance(raw.get("gate"), dict) or raw.get("gate") is True or capability in _GATE_WORDS:
        return "gate"
    if raw.get("wait_seconds") is not None or capability in _WAIT_WORDS:
        return "wait"
    if raw.get("run_workflow") or capability in _SUBWORKFLOW_WORDS:
        return "run_workflow"
    if isinstance(raw.get("mcp_tool"), dict):
        return "mcp_tool"
    if raw.get("skill") and not capability:
        # `{id, skill}` is a shape the tool documents; it was refused here as "has no
        # capability" because only the other shapes were mapped before this check.
        return "custom"
    return capability


def _clean_step_id(basis: str, index: int, seen: set[str]) -> str:
    """A step id unique within `seen`. A repeated id is renamed, not refused: two previews
    are two steps."""
    step_id = re.sub(r"[^a-z0-9_]+", "_", str(basis).strip().lower()) or f"step_{index}"
    base = step_id
    suffix = 2
    while step_id in seen:
        step_id = f"{base}_{suffix}"
        suffix += 1
    seen.add(step_id)
    return step_id


def _listed_step_ids(steps: list) -> list[str]:
    """The id each sequence item will take, in order. Inserted condition steps are not here."""
    seen: set[str] = set()
    ids: list[str] = []
    for index, raw in enumerate(steps):
        if isinstance(raw, str):
            raw = {"capability": raw}
        if not isinstance(raw, dict):
            ids.append("")
            continue
        if isinstance(raw.get("typed_decision"), dict):
            basis = str(raw.get("id") or "typed_decision")
        else:
            basis = str(raw.get("id") or _draft_capability(raw))
        ids.append(_clean_step_id(basis, index, seen))
    return ids


def _step_ref(value: Any) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", str(value or "").strip().lower())


def _typed_decision_error(raw: dict, index: int, known_ids: set[str]) -> Optional[str]:
    """Why this item is not a typed decision followed by a real branch, or None."""
    from .typed_decisions import step_problems as typed_decision_step_problems

    spec = raw.get("typed_decision")
    if not isinstance(spec, dict):
        return f"step {index + 1} typed_decision must be an object"
    if "state" not in raw or raw.get("state") in (None, ""):
        return f"step {index + 1} must wire 'state' — the thing being judged"
    step_label = str(raw.get("id") or f"step_{index + 1}")
    binding_problems = typed_decision_step_problems(
        step_label, _typed_decision_binding(spec, raw.get("state"))
    )
    if binding_problems:
        return binding_problems[0]

    options = spec.get("options")
    assert isinstance(options, dict)

    if raw.get("on_low_confidence") is not None:
        low_target = _step_ref(raw.get("on_low_confidence"))
        if not low_target or low_target not in known_ids:
            return f"step {index + 1} on_low_confidence must name a step in this workflow"

    if isinstance(raw.get("branches"), dict):
        branches: dict[Any, Any] = raw["branches"]
        if not branches:
            return f"step {index + 1} branches must map option labels to step ids"
        fallback_raw = raw.get("default") if raw.get("default") is not None else raw.get("on_false")
        if fallback_raw is not None:
            fb_target = _step_ref(fallback_raw)
            if not fb_target or fb_target not in known_ids:
                return f"step {index + 1} default must name a step in this workflow"
        else:
            fb_target = ""
        mapped_options: list[str] = []
        for opt_key, target_raw in branches.items():
            opt = str(opt_key)
            if opt not in options:
                return f"step {index + 1} branch '{opt}' is not one of its options"
            target = _step_ref(target_raw)
            if not target or target not in known_ids:
                return f"step {index + 1} branch '{opt}' must name a step in this workflow"
            mapped_options.append(opt)
        if not fb_target:
            missing = [str(k) for k in options if str(k) not in mapped_options]
            if missing:
                return (
                    f"step {index + 1} branches must map every option (missing: "
                    f"{', '.join(missing)}) or provide default/on_false"
                )
            if len(mapped_options) < 2:
                return f"step {index + 1} branches must map at least two outcomes"
        return None

    if raw.get("true_value") not in options:
        return f"step {index + 1} true_value must be one of its options"
    for arm in ("on_true", "on_false"):
        if not str(raw.get(arm) or "").strip():
            return f"step {index + 1} {arm} must name a step in this workflow"
        target = _step_ref(raw.get(arm))
        if not target or target not in known_ids:
            return f"step {index + 1} {arm} must name a step in this workflow"
    return None


def _build_typed_decision_steps(
    raw: dict, step_id: str, index: int, seen: set[str]
) -> tuple[list[dict[str, Any]], set[str]]:
    """Build the capability step and its paired condition chain (binary or multi-outcome)."""
    binding = _typed_decision_binding(raw["typed_decision"], raw.get("state"))
    low_conf_target = (
        _step_ref(raw.get("on_low_confidence"))
        if raw.get("on_low_confidence") is not None
        else ""
    )

    conditions: list[dict[str, Any]] = []
    targets: set[str] = set()

    if isinstance(raw.get("branches"), dict):
        branches: dict[Any, Any] = raw["branches"]
        fallback_raw = raw.get("default") if raw.get("default") is not None else raw.get("on_false")
        fallback_target = _step_ref(fallback_raw) if fallback_raw is not None else ""
        items = [(str(opt), _step_ref(tgt)) for opt, tgt in branches.items()]
        if fallback_target:
            checks = items
            final_false = fallback_target
        else:
            checks = items[:-1]
            final_false = items[-1][1]
        targets.add(final_false)
        for _, tgt in checks:
            targets.add(tgt)

        cond_ids = [
            _clean_step_id(f"{step_id}_branch", index, seen)
            for _ in checks
        ]
        for idx, ((opt_val, true_to), cond_id) in enumerate(zip(checks, cond_ids)):
            false_to = cond_ids[idx + 1] if idx + 1 < len(cond_ids) else final_false
            conditions.append({
                "id": cond_id,
                "kind": "condition",
                "next": [],
                "binding": {},
                "expression": {
                    "path": f"steps.{step_id}.output.answer",
                    "op": "eq",
                    "value": opt_val,
                },
                "on_true": true_to,
                "on_false": false_to,
            })
    else:
        # The condition is its own step. `next` on it would be a third edge: `_targets`
        # unions `next` with on_true and on_false.
        condition_id = _clean_step_id(f"{step_id}_branch", index, seen)
        true_to = _step_ref(raw.get("on_true"))
        false_to = _step_ref(raw.get("on_false"))
        conditions.append({
            "id": condition_id,
            "kind": "condition",
            "next": [],
            "binding": {},
            "expression": {
                "path": f"steps.{step_id}.output.answer",
                "op": "eq",
                "value": raw.get("true_value"),
            },
            "on_true": true_to,
            "on_false": false_to,
        })
        targets.update((true_to, false_to))

    entry_cond_id = conditions[0]["id"]
    if low_conf_target:
        conf_id = _clean_step_id(f"{step_id}_confidence", index, seen)
        conf_step = {
            "id": conf_id,
            "kind": "condition",
            "next": [],
            "binding": {},
            "expression": {
                "path": f"steps.{step_id}.output.confident",
                "op": "truthy",
            },
            "on_true": entry_cond_id,
            "on_false": low_conf_target,
        }
        conditions.insert(0, conf_step)
        entry_cond_id = conf_id
        targets.add(low_conf_target)

    decision_step = {
        "id": step_id,
        "kind": "capability",
        "next": [entry_cond_id],
        "binding": binding,
    }
    return [decision_step, *conditions], targets


def _typed_decision_binding(spec: dict, state: Any) -> dict[str, Any]:
    decision: dict[str, Any] = {
        "question": spec.get("question"),
        "options": spec.get("options"),
    }
    if "min_confidence" in spec and spec.get("min_confidence") is not None:
        decision["min_confidence"] = spec["min_confidence"]
    return {"typed_decision": decision, "inputs": {"state": state}}


def _agent_step_binding(raw: dict[str, Any]) -> dict[str, Any]:
    """An agent step from what a model wrote: an instruction, and optionally a scope.

    The instruction defaults to the run's own `instructions` field — "say what you want when you
    start it", the shape almost every one of these has — and a literal pins it.
    """
    said = raw.get("instructions")
    if said is None and (raw.get("input") or {}).get("instructions") not in (None, ""):
        said = raw["input"]["instructions"]
    if said is None or (isinstance(said, str) and not said.strip()):
        said = {"from_input": "instructions"}
    binding: dict[str, Any] = {
        "agent_work": True,
        "inputs": {**(raw.get("input") or {}), "instructions": said},
    }
    for field, source in (("skills", "skills"), ("mcp", "mcp"), ("mcp", "mcp_servers"),
                          ("produces", "produces"), ("agents", "agents")):
        value = raw.get(source)
        if isinstance(value, list) and value:
            binding[field] = [str(v).strip() for v in value if str(v).strip()]
    if raw.get("max_steps"):
        binding["max_steps"] = int(raw["max_steps"])
    return binding


def _drafted_input_details(raw: Any, details: Any = None) -> dict[str, dict[str, Any]]:
    """`inputs` as a model writes it — names, or {name, title, description, required, format} —
    with `input_details` ({name: {title, description, required}}) folded in.

    NOT `_declared_inputs`, which reads a PUBLISHED version's input_schema in either shape. This
    helper was first written under that same name further down the module; Python kept the later
    definition, so `describe_workflow_run` began reading JSON Schema with it and reported inputs
    called "required" and "properties" again — the exact incident `_declared_inputs` was written
    to end. test_no_module_defines_a_name_twice now refuses any such shadowing."""
    out: dict[str, dict[str, Any]] = {}
    for item in raw or []:
        if isinstance(item, dict) and str(item.get("name") or "").strip():
            out[str(item["name"]).strip()] = dict(item)
        elif str(item).strip() and not isinstance(item, dict):
            out[str(item).strip()] = {}
    if isinstance(details, dict):
        for name, said in details.items():
            if str(name).strip() and isinstance(said, dict):
                out.setdefault(str(name).strip(), {}).update(said)
    return out


def _wire_inputs(built: list[dict[str, Any]], declared: set[str]) -> None:
    """Point each step's unset required inputs at whatever upstream produces them.

    A drafted sequence, in order: the same rule as `wire_spec`, over a chain. A custom step still
    names its capability (`_capability`) and that is where `produces` is declared — so this
    works for a skill-bound step exactly as for a standard one.
    """
    caps = services_module("workflow_capabilities")
    palette = {x["key"]: x for x in caps.palette()}

    def contract(entry: dict[str, Any]) -> tuple[list[str], list[str]]:
        binding = entry.get("binding") or {}
        cap = palette.get(str(binding.get("capability") or entry.get("_capability") or ""))
        if not cap:
            return [], []
        return list(cap.get("required_inputs") or ()), list(cap.get("produces") or ())

    order = [str(entry["id"]) for entry in built]
    _wire(built, order, {step_id: set(order[:i]) for i, step_id in enumerate(order)},
          contract, declared)


def _wire(
    steps: list[dict[str, Any]],
    order: list[str],
    upstream: dict[str, set[str]],
    contract: Callable[[dict[str, Any]], tuple[list[str], list[str]]],
    declared: set[str],
) -> list[dict[str, Any]]:
    """THE WIRING RULE, once. Mutates `steps`; returns what it connected.

    An input is satisfied by the NEAREST EARLIER STEP that produces a field of that name —
    nearest in `order`, among the steps `upstream` of it — and otherwise by the run's own input
    when the workflow declares one by that name. The console's `wireInputs` mirrors this.
    """
    position = {step_id: index for index, step_id in enumerate(order)}
    by_id = {str(step.get("id")): step for step in steps}
    wired: list[dict[str, Any]] = []
    for step_id in order:
        entry = by_id.get(step_id)
        if entry is None:
            continue
        required, _ = contract(entry)
        if not required:
            continue
        binding = entry.get("binding") if isinstance(entry.get("binding"), dict) else {}
        inputs = dict(binding.get("inputs") or {})
        changed = False
        for name in required:
            if inputs.get(name) not in (None, ""):
                continue
            producers = [other for other in upstream.get(step_id, ())
                         if other in by_id and name in contract(by_id[other])[1]]
            if producers:
                source = max(producers, key=lambda other: position.get(other, -1))
                inputs[name] = {"from_step": source, "field": name}
            elif name in declared:
                # The operator supplies it when they start the workflow. The first step of a
                # chain has no upstream by definition, so this is its only truthful wiring.
                inputs[name] = {"from_input": name}
            else:
                # OTHERWISE LEFT UNSET, DELIBERATELY.
                #
                # Wiring every unmatched input `from_input` would satisfy the validator and
                # produce a workflow that publishes cleanly and dies at run time on a value
                # nobody supplies — `run_id`, say, which is PRODUCED by a build step and is not
                # something an operator types. A spec the validator accepts but the runtime
                # reads differently is the worst outcome available here; refusing with "needs
                # 'run_id', which is not set" names the real design error.
                continue
            changed = True
            wired.append({"step_id": step_id, "input": name, "source": inputs[name]})
        if changed:
            binding["inputs"] = inputs
            entry["binding"] = binding
    return wired


def _ensure_steps_for_skills(connection, project_id: str, spec: dict, actor: str) -> list[str]:
    """Define a custom step for any binding that names a skill but has no step yet.

    THE TWO OBJECTS, AND WHY CONFUSING THEM LOOKED LIKE AN UNRESPONSIVE BUTTON.
    A SKILL is the unit of doing — `video.bookend`, `publish_youtube`. A CUSTOM STEP is a
    workflow-shaped wrapper around one, with a label, inputs and a risk tier, so a graph can
    place it. A model asked for a workflow names skills, because that is what the work IS; the
    step is bookkeeping it has no reason to know about.

    Both kinds of skill count: `skill_definitions` holds what this project authored, and the
    entitlements catalogue holds what BOSS ships. Only the first was ever checked, so every
    built-in — the whole media pipeline — read as "this project does not have that skill".

    Returns the step keys it created, so the caller can say what it did.
    """
    steps_service = services_module("workflow_custom_steps")
    skills = services_module("skill_definitions")
    created: list[str] = []
    for entry in spec.get("steps", []):
        binding = entry.get("binding") or {}
        wanted = str(binding.get("custom_step") or "").strip()
        if not wanted:
            continue
        existing = connection.execute(
            text("SELECT step_key FROM workflow_custom_steps "
                  "WHERE project_id = :p AND step_key = :k LIMIT 1"),
            {"p": project_id, "k": wanted},
        ).first()
        if existing:
            continue
        # Not a step. Is it a skill — authored, or one BOSS ships?
        source = skills._skill_exists(connection, project_id, wanted)
        if source is None:
            # Leave it. `_draft_problems` says which skills this project has, which is a more
            # useful sentence than anything invented here.
            continue
        # A step key cannot hold a dot; a skill id routinely does (`video.bookend`).
        step_key = re.sub(r"[^a-z0-9_]+", "_", wanted.lower()).strip("_")[:48]
        label = wanted.replace(".", " ").replace("_", " ").strip().title()
        try:
            steps_service.create(
                connection, project_id=project_id, actor=actor,
                step_key=step_key, label=label,
                summary=f"Runs the {wanted} skill.",
                binding_kind="skill", skill_id=wanted,
                inputs=[], produces=[], knowledge="",
            )
        except Exception:  # noqa: BLE001 — a step that will not define is a problem
            continue                                   # _draft_problems reports it properly
        binding["custom_step"] = step_key
        created.append(step_key)
    return created


def _resolve_subworkflows(connection, project_id: str, spec: dict) -> list[str]:
    """Point each "run another workflow" step at the live version of the workflow it names."""
    problems: list[str] = []
    for entry in spec.get("steps", []):
        if "_workflow_key" not in entry:
            continue
        key = entry.pop("_workflow_key")
        version = connection.execute(
            text("SELECT active_version_id FROM workflow_definitions "
                  "WHERE project_id = :p AND workflow_key = :k LIMIT 1"),
            {"p": project_id, "k": key},
        ).scalar() if key else None
        if not version:
            problems.append(
                f"step '{entry.get('id')}' runs workflow '{key or '?'}', which this project has "
                "no published version of. Name a workflow this project has "
                "(describe_workflow lists them).")
            continue
        entry["binding"]["workflow_version_id"] = str(version)
    return problems


def _ensure_steps_for_mcp_tools(connection, project_id: str, spec: dict, actor: str) -> list[str]:
    """Bind each `{mcp_tool: {server, tool}}` step to a custom step that runs that tool.

    Reuses a step already bound to the same server and tool, and defines one otherwise — the
    same thing the builder's "New step" does — so a drafted MCP step is an ordinary custom step.
    A server that is not registered is left unbound; `_draft_problems` says so.
    """
    step_agents = services_module("step_agents")
    steps_service = services_module("workflow_custom_steps")
    created: list[str] = []
    for entry in spec.get("steps", []):
        wanted = entry.pop("_mcp_tool", None)
        if not wanted:
            continue
        servers, missing = step_agents.resolve_mcp(connection, project_id, [wanted["server"]])
        if missing or not wanted["tool"]:
            entry["binding"]["custom_step"] = (
                f"mcp:{wanted['server'] or '?'}:{wanted['tool'] or '?'}")
            continue
        server = servers[0]
        existing = connection.execute(
            text("SELECT step_key FROM workflow_custom_steps WHERE project_id = :p "
                  "AND binding_kind = 'mcp_tool' AND mcp_server_id = :s AND mcp_tool_name = :t "
                  "ORDER BY created_at LIMIT 1"),
            {"p": project_id, "s": server["id"], "t": wanted["tool"]},
        ).scalar()
        if existing:
            entry["binding"]["custom_step"] = str(existing)
            continue
        label = f"{server['name']} {wanted['tool']}".replace("_", " ").strip().title()
        try:
            made = steps_service.create(
                connection, project_id=project_id, actor=actor, label=label,
                summary=f"Calls {wanted['tool']} on {server['name']}.",
                binding_kind="mcp_tool", mcp_server_id=str(server["id"]),
                mcp_tool_name=wanted["tool"], inputs=[], produces=[], knowledge="",
            )
        except Exception:  # noqa: BLE001 — reported by _draft_problems as a missing step
            entry["binding"]["custom_step"] = f"mcp:{server['name']}:{wanted['tool']}"
            continue
        entry["binding"]["custom_step"] = made["step_key"]
        created.append(made["step_key"])
    return created




# ── Wiring a whole spec (the editor's Auto-wire, server side) ─────────────────────────────────


def _declared_input_names(schema: Any) -> set[str]:
    """Every field a workflow's start form asks for, in either shape it is written in.

    Not `workflows.declared_input_names`, which reads only the REQUIRED list of JSON Schema: an
    optional field the operator may fill is still a field a step can be wired to.
    """
    if not isinstance(schema, dict) or not schema:
        return set()
    if "required" in schema or "properties" in schema:
        names = {str(n) for n in schema.get("required") or [] if str(n).strip()}
        properties = schema.get("properties")
        if isinstance(properties, dict):
            names |= {str(n) for n in properties}
        return names
    return {str(n) for n in schema}


def graph_order(spec: dict[str, Any]) -> tuple[list[str], dict[str, set[str]]]:
    """The steps in flow order, and every step upstream of each.

    Flow order is topological over every edge the runtime follows (`next`, branches, joins,
    condition arms, loop bodies), ties broken by the order the steps are written in. Anything a
    cycle leaves out is appended in written order, so a half-edited spec still wires.
    """
    from .workflows import _targets

    steps = [s for s in spec.get("steps") or [] if isinstance(s, dict) and s.get("id")]
    ids = [str(s["id"]) for s in steps]
    known = set(ids)
    edges = {str(s["id"]): [t for t in _targets(s) if t in known] for s in steps}
    incoming = {step_id: 0 for step_id in ids}
    for targets in edges.values():
        for target in targets:
            incoming[target] += 1
    ready = [step_id for step_id in ids if incoming[step_id] == 0]
    order: list[str] = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for target in edges[current]:
            incoming[target] -= 1
            if incoming[target] == 0:
                ready.append(target)
        ready.sort(key=ids.index)
    order += [step_id for step_id in ids if step_id not in order]

    parents: dict[str, set[str]] = {step_id: set() for step_id in ids}
    for source, targets in edges.items():
        for target in targets:
            parents[target].add(source)
    upstream: dict[str, set[str]] = {}
    for step_id in ids:
        seen: set[str] = set()
        frontier = list(parents[step_id])
        while frontier:
            parent = frontier.pop()
            if parent in seen or parent == step_id:
                continue
            seen.add(parent)
            frontier.extend(parents[parent])
        upstream[step_id] = seen
    return order, upstream


def step_contracts(connection: Optional[Connection], project_id: str
                   ) -> Callable[[dict[str, Any]], tuple[list[str], list[str]]]:
    """What each step needs and makes: (required inputs, produced fields).

    A built-in step's come from its capability, a custom step's from its definition, and an
    agent task makes what its `produces` lists (it needs only its instruction, which the
    operator writes). Control steps neither need nor make anything.
    """
    caps = services_module("workflow_capabilities")
    custom: dict[str, dict[str, Any]] = {}
    if connection is not None:
        custom = {s["step_key"]: s for s in
                  services_module("workflow_custom_steps").list_steps(connection, project_id)}

    def contract(step: dict[str, Any]) -> tuple[list[str], list[str]]:
        binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
        if step.get("kind") != "capability":
            return [], []
        if binding.get("agent_work"):
            return [], [str(p) for p in binding.get("produces") or [] if str(p).strip()]
        if binding.get("custom_step"):
            own = custom.get(str(binding["custom_step"])) or {}
            return ([str(i["name"]) for i in own.get("inputs") or []
                     if isinstance(i, dict) and i.get("required") and i.get("name")],
                    [str(p) for p in own.get("produces") or []])
        key = str(binding.get("capability") or "")
        if key in caps.CAPABILITIES:
            capability = caps.get(key)
            return list(capability.required_inputs), list(capability.produces)
        return [], []

    return contract


def wire_spec(connection: Optional[Connection], project_id: str, spec: dict[str, Any],
              ids: Optional[list[str]] = None) -> dict[str, Any]:
    """Connect every unset required input in `spec` (or only in steps `ids`). Writes nothing.

    Returns {"spec": the wired copy, "wired": [{step_id, input, source}]}. An input already set
    is never changed, and one nothing upstream makes and the start form does not declare is
    left unset for Check to name.
    """
    wired_spec = copy.deepcopy(spec) if isinstance(spec, dict) else {"steps": []}
    order, upstream = graph_order(wired_spec)
    if ids is not None:
        wanted = {str(i) for i in ids}
        order_to_wire = [step_id for step_id in order if step_id in wanted]
    else:
        order_to_wire = order
    contract = step_contracts(connection, project_id)
    position = {step_id: index for index, step_id in enumerate(order)}
    # Producers are judged in full flow order, whichever steps are being wired.
    steps = [s for s in wired_spec.get("steps") or [] if isinstance(s, dict)]
    wired = _wire(steps, sorted(order_to_wire, key=position.get), upstream, contract,
                  _declared_input_names(wired_spec.get("input_schema")))
    return {"spec": wired_spec, "wired": wired}


# ── Describe it: a draft from a sentence (the editor's empty state) ───────────────────────────


class DraftError(RuntimeError):
    """The model's answer could not be turned into a workflow. Says why, for the operator."""


class NoModelError(DraftError):
    """This project has no model to draft with."""


#: What a step may be, in the words the model writes them. The `draft_workflow` tool documents
#: the same shapes to the chat agent; both go through `_spec_from_steps`.
STEP_SHAPES = (
    "{id, capability, captain?, approval?} a built-in step; "
    "{id, skill: <custom step key>, captain?} runs one of this project's own steps; "
    "{id, agent: true, instructions?, captain?, skills?: [...], mcp?: [server names], "
    "produces?: [...]} lets an agent work it out (instructions default to the run's "
    "'instructions' input; leave captain out and BOSS picks the agent holding the skills); "
    "{id, gate: {question, guidance}} stops for a person; {id, wait_seconds} pauses. "
    "{id, typed_decision: {question, options, min_confidence?}, state, true_value, on_true, "
    "on_false} asks one question and then branches (or use branches: {option: step_id, ...} "
    "with optional default and on_low_confidence for 3+ outcomes). true_value is the option "
    "key that takes on_true; on_true, on_false, and branch targets name other steps in this "
    "list. min_confidence is optional. "
    "`captain` is one of the project's agents. `approval` is 'manual' or 'auto'. Any step may carry "
    "input: {name: literal | {from_step, field} | {from_input}} (deployment_target: <id> sets a "
    "deploy step's target); an input left out is connected to the nearest earlier step that "
    "makes it."
)


def model_connected(connection: Connection, settings: Any, project_id: str) -> bool:
    """Whether this project can ask a model anything — the same check a run's checklist makes."""
    from .workflow_readiness import check

    return bool(check(connection, settings, project_id, "model")[0])


def _ask_model(connection: Connection, settings: Any, project_id: str, prompt: str) -> str:
    """One drafting question to the project's chat model. Raises whatever the adapter raises."""
    from . import model_routing

    reply = model_routing.project_chat_adapter(connection, settings, project_id).create_text_response(
        prompt,
        system_prompt="You design delivery workflows as a list of steps. You output JSON only.",
    )
    if isinstance(reply, tuple):
        return str(reply[1] if len(reply) > 1 else reply[0] or "")
    return str(reply or "")


def _draft_prompt(description: str, palette: dict[str, Any]) -> str:
    def listed(values: Any) -> str:
        return ", ".join(str(v) for v in list(values or [])[:8]) or "nothing"

    capabilities = "\n".join(
        f"- {c['key']}: {c['label']} — {c['summary']} "
        f"(needs {listed(c['required_inputs'])}; makes {listed(c['produces'])})"
        for c in palette["capabilities"])
    own = "\n".join(f"- {s['step_key']}: {s['label']} — {s.get('summary') or ''}"
                    for s in palette["custom_steps"]) or "- (none)"
    agents = "\n".join(f"- {a['role_key']}: {a['name']} (holds {listed(a.get('holds'))})"
                       for a in palette["agents"]) or "- (none)"
    return (
        "Design a workflow for this request. Reply with ONE JSON object and nothing else:\n"
        '{"name": "<3-6 word name>", "description": "<one sentence>", '
        '"steps": [...], "inputs": ["<what the operator supplies at start>"]}\n\n'
        f"Each step is one of: {STEP_SHAPES}\n\n"
        f"Built-in capabilities:\n{capabilities}\n\n"
        f"This project's own steps:\n{own}\n\n"
        f"This project's agents:\n{agents}\n\n"
        "Prefer built-in capabilities and this project's own steps; use an agent step for "
        "anything they do not cover. Put a gate before anything risky. 2 to 12 steps.\n\n"
        f"Request: {description.strip()}"
    )


def _only_json(value: str) -> dict[str, Any]:
    trimmed = str(value or "").strip()
    if trimmed.startswith("```"):
        trimmed = trimmed.strip("`")
        trimmed = trimmed[4:] if trimmed.startswith("json") else trimmed
    start, end = trimmed.find("{"), trimmed.rfind("}")
    if start == -1 or end <= start:
        raise DraftError("The model did not answer with a workflow. Try describing it again.")
    try:
        parsed = json.loads(trimmed[start:end + 1])
    except ValueError as error:
        raise DraftError("The model's answer was not readable. Try describing it again.") \
            from error
    if not isinstance(parsed, dict):
        raise DraftError("The model did not answer with a workflow. Try describing it again.")
    return parsed


def _bind_named_tools(connection: Connection, project_id: str, spec: dict[str, Any]) -> None:
    """Resolve what a drafted step names WITHOUT defining anything (the editor's draft writes
    nothing; the tool's `_ensure_steps_for_*` define steps because it publishes).

    A named skill becomes the project's own step that runs it, when there is one, and otherwise
    an agent task limited to that skill; a named MCP tool likewise, limited to its server. Both
    are steps the operator can see and change before saving.
    """
    custom = services_module("workflow_custom_steps").list_steps(connection, project_id)
    step_agents = services_module("step_agents")
    by_key = {s["step_key"]: s for s in custom}
    by_skill = {str(s["skill_id"]): s for s in custom if s.get("skill_id")}
    for entry in spec.get("steps") or []:
        tool = entry.pop("_mcp_tool", None)
        binding = entry.get("binding") or {}
        if tool:
            servers, _ = step_agents.resolve_mcp(connection, project_id, [tool["server"]])
            server_id = str(servers[0]["id"]) if servers else ""
            match = next((s for s in custom if s.get("binding_kind") == "mcp_tool"
                          and s.get("mcp_tool_name") == tool["tool"]
                          and str(s.get("mcp_server_id") or "") == server_id), None)
            if server_id and match:
                binding["custom_step"] = match["step_key"]
                continue
            entry["binding"] = {
                "agent_work": True, "mcp": [tool["server"]] if tool["server"] else [],
                "inputs": {"instructions": f"Call {tool['tool'] or 'the tool'} on "
                                           f"{tool['server'] or 'the MCP server'}."}}
            continue
        wanted = str(binding.get("custom_step") or "")
        if not wanted or wanted in by_key:
            continue
        if wanted in by_skill:
            binding["custom_step"] = by_skill[wanted]["step_key"]
            continue
        entry["binding"] = {"agent_work": True, "skills": [wanted],
                            "inputs": {"instructions": f"Use the {wanted} skill."}}


def compile_answer(answer: Any, *, max_steps: Optional[int] = None) -> dict[str, Any]:
    """THE ONE PATH FROM A MODEL'S JSON TO A SPEC (BOSSAPP-1571): `{steps, inputs?,
    input_details?}` in the STEP_SHAPES grammar → the runtime's spec, chained and wired. Pure:
    reads nothing, writes nothing. Raises DraftError with the reason a model can act on (fed
    back as its one repair turn by every caller: Describe it, the fork and the design meeting).
    """
    if not isinstance(answer, dict):
        raise DraftError("The model did not answer with a workflow. Try describing it again.")
    steps = answer.get("steps")
    steps = steps if isinstance(steps, list) else []
    if max_steps is not None and len(steps) > int(max_steps):
        raise DraftError(f"{len(steps)} steps is more than the {int(max_steps)} a drafted "
                         "workflow may have. Merge steps that do one job.")
    spec = _spec_from_steps(steps, {
        "inputs": answer.get("inputs") if isinstance(answer.get("inputs"), list) else [],
        "input_details": answer.get("input_details")
        if isinstance(answer.get("input_details"), dict) else None}, lenient=True)
    if isinstance(spec, dict) and spec.get("ok") is False:
        raise DraftError(f"The draft could not be used: {spec.get('error')}.")
    return spec


def resolve_drafted(connection: Connection, project_id: str, spec: dict[str, Any]
                    ) -> dict[str, Any]:
    """A compiled draft resolved against THIS project, writing nothing: named skills and MCP
    tools bound to what exists (`_bind_named_tools`, never `_ensure_steps_*`), subworkflows
    pinned, inputs wired again now every step is resolved, private keys dropped."""
    _bind_named_tools(connection, project_id, spec)
    # A step naming a workflow this project does not have keeps an empty pin, for the
    # operator to point at one — Check names it — rather than refusing the whole draft.
    _resolve_subworkflows(connection, project_id, spec)
    # Wire again now every step is resolved: a custom step's inputs are its definition's.
    spec = wire_spec(connection, project_id, spec)["spec"]
    for entry in spec["steps"]:
        for private in ("_capability", "_mcp_tool", "_workflow_key"):
            entry.pop(private, None)
    return spec


def named(answer: Mapping[str, Any]) -> dict[str, Any]:
    """The draft's name and description, as the model gave them, tidied and bounded."""
    name = re.sub(r"\s+", " ", str(answer.get("name") or "")).strip()[:80] or "Drafted workflow"
    out: dict[str, Any] = {"name": name}
    if str(answer.get("description") or "").strip():
        out["description"] = str(answer["description"]).strip()[:500]
    return out


def draft_from_description(engine: Any, settings: Any, project_id: str,
                           description: str) -> dict[str, Any]:
    """A workflow drafted from a sentence, for the operator to review. Writes nothing.

    Reads what this project can use (its capabilities, its own steps, its agents), asks its
    model for a list of steps, and builds the spec the same way the chat agent's
    `draft_workflow` does — chained, and with every input wired that can be. The model is
    asked outside any transaction: a draft can take a minute, and a transaction held that long
    blocks the writes it was never going to make.
    """
    said = str(description or "").strip()
    if not said:
        raise DraftError("Say what the workflow should do.")
    with engine.connect() as connection:
        if not model_connected(connection, settings, project_id):
            raise NoModelError("no model")
        prompt = _draft_prompt(said, project_palette(connection, project_id))
        connection.rollback()
    # ONE RETRY, with the error fed back: this path is a single shot with no agent to read a
    # refusal and try again. Strict reading stays for the agent's own draft_workflow tool.
    spec: Any = None
    answer: dict[str, Any] = {}
    for attempt in (1, 2):
        with engine.connect() as connection:
            reply = _ask_model(connection, settings, project_id, prompt)
            connection.rollback()
        try:
            answer = _only_json(reply)
            spec = compile_answer(answer)
            break
        except DraftError as refused:
            if attempt == 2:
                raise
            prompt = (f"{prompt}\n\nYour previous answer was refused: {refused}\n"
                      "Reply again with ONE corrected JSON object.")
    with engine.connect() as connection:
        spec = resolve_drafted(connection, project_id, spec)
        connection.rollback()
    return {**named(answer), "spec": spec}


def project_palette(connection: Connection, project_id: str) -> dict[str, Any]:
    """What a draft may use in this project: the capabilities, its own enabled steps and its
    agents with what they hold — the four lists `_draft_prompt` renders."""
    return {
        "capabilities": services_module("workflow_capabilities").palette(),
        "custom_steps": [s for s in services_module("workflow_custom_steps").list_steps(
            connection, project_id) if s["enabled"]],
        "agents": services_module("step_agents").project_agents(connection, project_id),
    }
