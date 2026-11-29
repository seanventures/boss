"""Python Workflows-as-Code SDK over BOSS's canonical workflow spec (BOSSAPP-1517).

Authors define workflows in plain Python using ``@workflow``, ``@step``, and typed
primitive helpers (``hook_step``, ``approval_step``, ``typed_decision_step``,
``condition_step``, ``timer_step``, ``concurrency``). Every workflow compiles to
the exact canonical spec validated by
``boss_engine.services.workflows.normalise_workflow_spec`` and round-trips cleanly
between Python, canonical spec dicts, and YAML — zero user-code replay, recorded
step results only.
"""
from __future__ import annotations

import contextvars
import copy
import inspect
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union

import yaml

from ..services import workflow_concurrency
from ..services.workflows import (
    WorkflowValidationError,
    normalise_workflow_spec,
)

StepHandler = Callable[["StepContext"], Any]

_ACTIVE_WORKFLOW: contextvars.ContextVar[Optional["WorkflowDefinition"]] = (
    contextvars.ContextVar("_boss_active_workflow", default=None)
)

_CANONICAL_TOP_KEYS = frozenset(
    {"entry_step", "input_schema", "output_schema", "steps", "concurrency"}
)

_STEP_KNOWN_KEYS = frozenset(
    {
        "id",
        "kind",
        "title",
        "next",
        "binding",
        "approval",
        "captain",
        "max_attempts",
        "retry_backoff",
        "timeout_seconds",
        "on_error",
        "run_tags",
        "concurrency",
        "compensation",
        "expression",
        "on_true",
        "on_false",
        "branches",
        "join",
        "wait_for",
        "success_policy",
        "body",
        "max_iterations",
        "on_exhausted",
        "items",
        "max_items",
        "wait_seconds",
        "question",
        "guidance",
        "subject",
        "summary",
        "caller",
        "token",
        "payload_schema",
        "expires_in_seconds",
        "retain_seconds",
        "on_expiry",
        "default_payload",
    }
)


@dataclass(frozen=True)
class StepContext:
    """Execution context handed to a local or stubbed ``@step`` handler."""

    run_id: str
    project_id: str
    step_id: str
    attempt: int
    input: dict[str, Any] = field(default_factory=dict)
    steps: dict[str, dict[str, Any]] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    workflow_key: str = ""

    def step_output(self, step_id: str, default: Any = None) -> Any:
        """Return the recorded ``output`` dict of a previously completed step."""
        record = self.steps.get(step_id)
        if isinstance(record, Mapping):
            return record.get("output", default)
        return default


@dataclass(frozen=True)
class StepResult:
    """Structured return value for a ``@step`` handler in tests or local runs."""

    output: dict[str, Any] = field(default_factory=dict)
    cost_usd_micros: int = 0
    receipts: tuple[dict[str, Any], ...] = ()
    writer_provenance: Optional[str] = None


def concurrency(limit: int, key: Optional[str] = None) -> dict[str, Any]:
    """Declare a validated BOSS business concurrency limit (``{limit, key?}``)."""
    raw: dict[str, Any] = {"limit": limit}
    if key is not None:
        raw["key"] = key
    cfg, problems = workflow_concurrency.parse_concurrency_config(raw)
    if problems or cfg is None:
        raise WorkflowValidationError("; ".join(problems))
    return cfg.to_dict()


def _normalise_next(next_steps: Optional[Union[str, Sequence[str]]]) -> list[str]:
    if next_steps is None:
        return []
    if isinstance(next_steps, str):
        cleaned = next_steps.strip()
        return [cleaned] if cleaned else []
    return [str(item).strip() for item in next_steps if str(item or "").strip()]


class StepSpec:
    """One declarative step in a code-authored workflow, optionally bound to a local handler."""

    def __init__(
        self,
        spec: Mapping[str, Any],
        *,
        handler: Optional[StepHandler] = None,
    ) -> None:
        self._spec: dict[str, Any] = copy.deepcopy(dict(spec))
        self.handler: Optional[StepHandler] = handler

    @property
    def id(self) -> str:
        return str(self._spec.get("id") or "")

    @property
    def kind(self) -> str:
        return str(self._spec.get("kind") or "")

    @property
    def next(self) -> list[str]:
        return list(self._spec.get("next") or [])

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self._spec)

    def with_next(self, *step_ids: str) -> "StepSpec":
        updated = copy.deepcopy(self._spec)
        updated["next"] = [str(s).strip() for s in step_ids if str(s or "").strip()]
        return StepSpec(updated, handler=self.handler)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self.handler is None:
            raise TypeError(f"Step '{self.id}' ({self.kind}) has no Python handler attached.")
        return self.handler(*args, **kwargs)

    def __repr__(self) -> str:
        return f"StepSpec(id={self.id!r}, kind={self.kind!r}, next={self.next!r})"


def _register_if_active(step_spec: StepSpec) -> StepSpec:
    active = _ACTIVE_WORKFLOW.get()
    if active is not None:
        active.add_step(step_spec)
    return step_spec


def _build_step_dict(
    step_id: str,
    kind: str,
    *,
    title: Optional[str] = None,
    next: Optional[Union[str, Sequence[str]]] = None,
    binding: Optional[Mapping[str, Any]] = None,
    approval: Optional[Mapping[str, Any]] = None,
    captain: Optional[str] = None,
    max_attempts: int = 3,
    retry_backoff: Optional[Mapping[str, Any]] = None,
    timeout_seconds: Optional[int] = None,
    on_error: Optional[str] = None,
    run_tags: Optional[Mapping[str, str]] = None,
    concurrency: Optional[Union[Mapping[str, Any], int]] = None,
    compensation: Optional[Mapping[str, Any]] = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": step_id,
        "kind": kind,
        "max_attempts": max_attempts,
        "next": _normalise_next(next),
        "binding": copy.deepcopy(dict(binding)) if binding else {},
    }
    if title is not None:
        raw["title"] = title
    if approval is not None:
        raw["approval"] = copy.deepcopy(dict(approval))
    if captain is not None:
        raw["captain"] = captain
    if retry_backoff is not None:
        raw["retry_backoff"] = copy.deepcopy(dict(retry_backoff))
    if timeout_seconds is not None:
        raw["timeout_seconds"] = timeout_seconds
    if on_error is not None:
        raw["on_error"] = on_error
    if run_tags is not None:
        raw["run_tags"] = dict(run_tags)
    if concurrency is not None:
        raw["concurrency"] = (
            copy.deepcopy(dict(concurrency))
            if isinstance(concurrency, Mapping)
            else concurrency
        )
    if compensation is not None:
        raw["compensation"] = copy.deepcopy(dict(compensation))
    if extra:
        for k, v in extra.items():
            if v is not None:
                raw[k] = copy.deepcopy(v)
    return raw


def step(
    id: Optional[str] = None,
    *,
    kind: str = "task",
    title: Optional[str] = None,
    next: Optional[Union[str, Sequence[str]]] = None,
    binding: Optional[Mapping[str, Any]] = None,
    approval: Optional[Mapping[str, Any]] = None,
    captain: Optional[str] = None,
    max_attempts: int = 3,
    retry_backoff: Optional[Mapping[str, Any]] = None,
    timeout_seconds: Optional[int] = None,
    on_error: Optional[str] = None,
    run_tags: Optional[Mapping[str, str]] = None,
    concurrency: Optional[Union[Mapping[str, Any], int]] = None,
    compensation: Optional[Mapping[str, Any]] = None,
    **extra: Any,
) -> Callable[[StepHandler], StepSpec]:
    """Decorate a Python function as a BOSS workflow step.

    When evaluated inside a ``@workflow`` builder function, the step is
    automatically registered on that workflow. Standalone ``@step`` definitions
    can be passed to ``workflow(..., steps=[...])`` or ``wf.add_step(...)``.
    """

    def _decorator(fn: StepHandler) -> StepSpec:
        step_id = (id or fn.__name__).strip()
        raw = _build_step_dict(
            step_id=step_id,
            kind=kind,
            title=title,
            next=next,
            binding=binding,
            approval=approval,
            captain=captain,
            max_attempts=max_attempts,
            retry_backoff=retry_backoff,
            timeout_seconds=timeout_seconds,
            on_error=on_error,
            run_tags=run_tags,
            concurrency=concurrency,
            compensation=compensation,
            extra=extra,
        )
        return _register_if_active(StepSpec(raw, handler=fn))

    return _decorator


def hook_step(
    step_id: str,
    *,
    caller: Union[str, Mapping[str, Any]],
    next: Optional[Union[str, Sequence[str]]] = None,
    token: Optional[str] = None,
    payload_schema: Optional[Mapping[str, Any]] = None,
    expires_in_seconds: Optional[int] = None,
    retain_seconds: Optional[int] = None,
    on_expiry: str = "block",
    default_payload: Optional[Mapping[str, Any]] = None,
    title: Optional[str] = None,
    run_tags: Optional[Mapping[str, str]] = None,
    concurrency: Optional[Mapping[str, Any]] = None,
) -> StepSpec:
    """Create a canonical BOSS ``hook`` wait step (BOSSAPP-1516)."""
    extra: dict[str, Any] = {
        "caller": copy.deepcopy(dict(caller)) if isinstance(caller, Mapping) else caller,
        "on_expiry": on_expiry,
    }
    if token is not None:
        extra["token"] = token
    if payload_schema is not None:
        extra["payload_schema"] = copy.deepcopy(dict(payload_schema))
    if expires_in_seconds is not None:
        extra["expires_in_seconds"] = expires_in_seconds
    if retain_seconds is not None:
        extra["retain_seconds"] = retain_seconds
    if default_payload is not None:
        extra["default_payload"] = copy.deepcopy(dict(default_payload))
    raw = _build_step_dict(
        step_id=step_id,
        kind="hook",
        title=title,
        next=next,
        run_tags=run_tags,
        concurrency=concurrency,
        extra=extra,
    )
    return _register_if_active(StepSpec(raw))


def approval_step(
    step_id: str,
    *,
    question: str,
    guidance: str = "",
    next: Optional[Union[str, Sequence[str]]] = None,
    subject: Optional[Union[str, Sequence[str]]] = None,
    summary: Optional[Union[str, Sequence[str]]] = None,
    title: Optional[str] = None,
    run_tags: Optional[Mapping[str, str]] = None,
    concurrency: Optional[Mapping[str, Any]] = None,
) -> StepSpec:
    """Create a canonical BOSS ``decision`` approval gate step."""
    extra: dict[str, Any] = {
        "question": question,
        "guidance": guidance,
    }
    if subject is not None:
        extra["subject"] = list(subject) if not isinstance(subject, str) else subject
    if summary is not None:
        extra["summary"] = list(summary) if not isinstance(summary, str) else summary
    raw = _build_step_dict(
        step_id=step_id,
        kind="decision",
        title=title,
        next=next,
        run_tags=run_tags,
        concurrency=concurrency,
        extra=extra,
    )
    return _register_if_active(StepSpec(raw))


def typed_decision_step(
    step_id: str,
    *,
    question: str,
    options: Mapping[str, str],
    state_input: Any,
    min_confidence: Optional[float] = None,
    next: Optional[Union[str, Sequence[str]]] = None,
    max_attempts: int = 3,
    retry_backoff: Optional[Mapping[str, Any]] = None,
    timeout_seconds: Optional[int] = None,
    on_error: Optional[str] = None,
    title: Optional[str] = None,
    run_tags: Optional[Mapping[str, str]] = None,
    concurrency: Optional[Mapping[str, Any]] = None,
    handler: Optional[StepHandler] = None,
) -> StepSpec:
    """Create a canonical BOSS ``typed_decision`` capability step."""
    td_spec: dict[str, Any] = {
        "question": question,
        "options": dict(options),
    }
    if min_confidence is not None:
        td_spec["min_confidence"] = min_confidence
    binding: dict[str, Any] = {
        "typed_decision": td_spec,
        "inputs": {"state": copy.deepcopy(state_input)},
    }
    raw = _build_step_dict(
        step_id=step_id,
        kind="capability",
        title=title,
        next=next,
        binding=binding,
        max_attempts=max_attempts,
        retry_backoff=retry_backoff,
        timeout_seconds=timeout_seconds,
        on_error=on_error,
        run_tags=run_tags,
        concurrency=concurrency,
    )
    return _register_if_active(StepSpec(raw, handler=handler))


def condition_step(
    step_id: str,
    *,
    expression: Mapping[str, Any],
    on_true: str,
    on_false: str,
    title: Optional[str] = None,
) -> StepSpec:
    """Create a canonical BOSS declarative ``condition`` routing step."""
    raw = _build_step_dict(
        step_id=step_id,
        kind="condition",
        title=title,
        extra={
            "expression": copy.deepcopy(dict(expression)),
            "on_true": on_true,
            "on_false": on_false,
        },
    )
    return _register_if_active(StepSpec(raw))


def timer_step(
    step_id: str,
    *,
    wait_seconds: int,
    next: Optional[Union[str, Sequence[str]]] = None,
    title: Optional[str] = None,
) -> StepSpec:
    """Create a canonical BOSS durable ``timer`` step."""
    raw = _build_step_dict(
        step_id=step_id,
        kind="timer",
        title=title,
        next=next,
        extra={"wait_seconds": int(wait_seconds)},
    )
    return _register_if_active(StepSpec(raw))


class WorkflowDefinition:
    """Code-authored BOSS workflow backed by BOSS's canonical workflow spec."""

    def __init__(
        self,
        *,
        key: str,
        name: Optional[str] = None,
        description: str = "",
        entry_step: Optional[str] = None,
        input_schema: Optional[Mapping[str, Any]] = None,
        output_schema: Optional[Mapping[str, Any]] = None,
        concurrency: Optional[Mapping[str, Any]] = None,
        steps: Optional[Sequence[Union[StepSpec, Mapping[str, Any]]]] = None,
        extra_fields: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.key = str(key).strip()
        self.name = (name or self.key).strip()
        self.description = description
        self.entry_step = entry_step
        self.input_schema: dict[str, Any] = copy.deepcopy(dict(input_schema or {}))
        self.output_schema: dict[str, Any] = copy.deepcopy(dict(output_schema or {}))
        self.concurrency: Optional[dict[str, Any]] = (
            copy.deepcopy(dict(concurrency)) if concurrency is not None else None
        )
        self.extra_fields: dict[str, Any] = copy.deepcopy(dict(extra_fields or {}))
        self._steps: list[StepSpec] = []
        self._step_index: dict[str, int] = {}
        for item in steps or ():
            self.add_step(item)

    @property
    def steps(self) -> tuple[StepSpec, ...]:
        return tuple(self._steps)

    @property
    def handlers(self) -> dict[str, StepHandler]:
        return {
            s.id: s.handler
            for s in self._steps
            if s.handler is not None
        }

    def add_step(self, step_or_spec: Union[StepSpec, Mapping[str, Any]]) -> StepSpec:
        """Add or replace a step by id (idempotent when used with context registration)."""
        item = (
            step_or_spec
            if isinstance(step_or_spec, StepSpec)
            else StepSpec(step_or_spec)
        )
        if item.id in self._step_index:
            idx = self._step_index[item.id]
            self._steps[idx] = item
        else:
            self._step_index[item.id] = len(self._steps)
            self._steps.append(item)
        return item

    # Ergonomic alias
    add = add_step

    def step(
        self,
        id: Optional[str] = None,
        *,
        kind: str = "task",
        title: Optional[str] = None,
        next: Optional[Union[str, Sequence[str]]] = None,
        binding: Optional[Mapping[str, Any]] = None,
        approval: Optional[Mapping[str, Any]] = None,
        captain: Optional[str] = None,
        max_attempts: int = 3,
        retry_backoff: Optional[Mapping[str, Any]] = None,
        timeout_seconds: Optional[int] = None,
        on_error: Optional[str] = None,
        run_tags: Optional[Mapping[str, str]] = None,
        concurrency: Optional[Union[Mapping[str, Any], int]] = None,
        compensation: Optional[Mapping[str, Any]] = None,
        **extra: Any,
    ) -> Callable[[StepHandler], StepSpec]:
        """Method-style ``@wf.step(...)`` decorator bound directly to this workflow."""

        def _decorator(fn: StepHandler) -> StepSpec:
            step_id = (id or fn.__name__).strip()
            raw = _build_step_dict(
                step_id=step_id,
                kind=kind,
                title=title,
                next=next,
                binding=binding,
                approval=approval,
                captain=captain,
                max_attempts=max_attempts,
                retry_backoff=retry_backoff,
                timeout_seconds=timeout_seconds,
                on_error=on_error,
                run_tags=run_tags,
                concurrency=concurrency,
                compensation=compensation,
                extra=extra,
            )
            spec = StepSpec(raw, handler=fn)
            return self.add_step(spec)

        return _decorator

    def get_step(self, step_id: str) -> Optional[StepSpec]:
        idx = self._step_index.get(step_id)
        return self._steps[idx] if idx is not None else None

    def raw_spec(self) -> dict[str, Any]:
        entry = self.entry_step or (self._steps[0].id if self._steps else None)
        spec: dict[str, Any] = {
            **copy.deepcopy(self.extra_fields),
            "entry_step": entry,
            "input_schema": copy.deepcopy(self.input_schema),
            "output_schema": copy.deepcopy(self.output_schema),
            "steps": [s.to_dict() for s in self._steps],
        }
        if self.concurrency is not None:
            spec["concurrency"] = copy.deepcopy(self.concurrency)
        return spec

    def validate(
        self,
        roster: Optional[Iterable[str]] = None,
        *,
        check_agents: bool = False,
        require_gate_question: bool = False,
    ) -> list[dict[str, Any]]:
        """Validate against ``normalise_workflow_spec`` and return all problems."""
        _, problems = normalise_workflow_spec(
            self.raw_spec(),
            roster=roster,
            check_agents=check_agents,
            require_gate_question=require_gate_question,
        )
        return problems

    def to_spec(
        self,
        *,
        validate: bool = True,
        roster: Optional[Iterable[str]] = None,
        check_agents: bool = False,
        require_gate_question: bool = False,
    ) -> dict[str, Any]:
        """Compile to BOSS's canonical normalized workflow spec dictionary."""
        normalised, problems = normalise_workflow_spec(
            self.raw_spec(),
            roster=roster,
            check_agents=check_agents,
            require_gate_question=require_gate_question,
        )
        if validate and problems:
            summary = "; ".join(p.get("detail", str(p)) for p in problems)
            raise WorkflowValidationError(
                f"Workflow '{self.key}' failed validation: {summary}",
                problems=problems,
            )
        return normalised

    def to_yaml(
        self,
        *,
        validate: bool = True,
        roster: Optional[Iterable[str]] = None,
        check_agents: bool = False,
        require_gate_question: bool = False,
    ) -> str:
        """Export the canonical normalized workflow spec as deterministic YAML."""
        spec = self.to_spec(
            validate=validate,
            roster=roster,
            check_agents=check_agents,
            require_gate_question=require_gate_question,
        )
        return yaml.safe_dump(spec, sort_keys=False, allow_unicode=True)

    def __repr__(self) -> str:
        return (
            f"WorkflowDefinition(key={self.key!r}, entry_step={self.entry_step!r}, "
            f"steps={len(self._steps)})"
        )


def workflow(
    key: str,
    *,
    name: Optional[str] = None,
    description: str = "",
    entry_step: Optional[str] = None,
    input_schema: Optional[Mapping[str, Any]] = None,
    output_schema: Optional[Mapping[str, Any]] = None,
    concurrency: Optional[Mapping[str, Any]] = None,
    steps: Optional[Sequence[Union[StepSpec, Mapping[str, Any]]]] = None,
) -> Any:
    """Create or decorate a BOSS workflow definition.

    Supports both decorator usage::

        @workflow(key="release_train", input_schema={"repo": "string"})
        def release_train():
            @step(id="build", next=["approve"])
            def build(ctx): ...
            approval_step("approve", question="Ship to production?")

    and builder-argument usage::

        @workflow(key="release_train")
        def release_train(wf):
            @wf.step(id="build")
            def build(ctx): ...

    as well as direct functional construction when ``steps`` is passed::

        wf = workflow(key="simple", steps=[step_a, step_b])
    """
    wf = WorkflowDefinition(
        key=key,
        name=name,
        description=description,
        entry_step=entry_step,
        input_schema=input_schema,
        output_schema=output_schema,
        concurrency=concurrency,
        steps=steps,
    )
    if steps is not None:
        return wf

    def _decorator(fn: Callable[..., Any]) -> WorkflowDefinition:
        if not wf.description and fn.__doc__:
            wf.description = inspect.cleandoc(fn.__doc__)
        sig = inspect.signature(fn)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        token = _ACTIVE_WORKFLOW.set(wf)
        try:
            returned = fn(wf) if params else fn()
        finally:
            _ACTIVE_WORKFLOW.reset(token)
        if isinstance(returned, Sequence) and not isinstance(returned, (str, bytes)):
            for item in returned:
                if isinstance(item, (StepSpec, Mapping)):
                    wf.add_step(item)
        return wf

    return _decorator


def from_spec(
    spec: Mapping[str, Any],
    *,
    key: Optional[str] = None,
    name: Optional[str] = None,
    description: str = "",
    validate: bool = True,
    roster: Optional[Iterable[str]] = None,
    check_agents: bool = False,
    require_gate_question: bool = False,
) -> WorkflowDefinition:
    """Import a canonical BOSS workflow spec dictionary into a ``WorkflowDefinition``."""
    normalised, problems = normalise_workflow_spec(
        copy.deepcopy(dict(spec)),
        roster=roster,
        check_agents=check_agents,
        require_gate_question=require_gate_question,
    )
    if validate and problems:
        summary = "; ".join(p.get("detail", str(p)) for p in problems)
        raise WorkflowValidationError(
            f"Workflow spec failed validation: {summary}",
            problems=problems,
        )
    resolved_key = str(
        key or normalised.get("workflow_key") or normalised.get("key") or "imported_workflow"
    ).strip()
    extra = {
        k: v
        for k, v in normalised.items()
        if k not in _CANONICAL_TOP_KEYS
    }
    return WorkflowDefinition(
        key=resolved_key,
        name=name or resolved_key,
        description=description,
        entry_step=normalised.get("entry_step"),
        input_schema=normalised.get("input_schema") or {},
        output_schema=normalised.get("output_schema") or {},
        concurrency=normalised.get("concurrency"),
        steps=[StepSpec(s) for s in normalised.get("steps") or []],
        extra_fields=extra,
    )


def from_yaml(
    yaml_text: str,
    *,
    key: Optional[str] = None,
    name: Optional[str] = None,
    description: str = "",
    validate: bool = True,
    roster: Optional[Iterable[str]] = None,
    check_agents: bool = False,
    require_gate_question: bool = False,
) -> WorkflowDefinition:
    """Parse canonical BOSS workflow YAML into a validated ``WorkflowDefinition``."""
    parsed = yaml.safe_load(yaml_text)
    if not isinstance(parsed, Mapping):
        raise WorkflowValidationError("Workflow YAML must deserialize to a mapping object.")
    return from_spec(
        parsed,
        key=key,
        name=name,
        description=description,
        validate=validate,
        roster=roster,
        check_agents=check_agents,
        require_gate_question=require_gate_question,
    )
