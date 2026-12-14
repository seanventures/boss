"""How an incident ticket was filed, in neutral words.

Every org names its filing channels differently (an alarm integration, a support desk, a person
filing by hand). Vigil keeps four concepts and lets the org map its own values and patterns to
them in the health skill (``investigate.tickets.jira_mcp.channels``); nothing org-specific ships:

    alarm        "Alarm-filed"    an alert or monitor opened the ticket
    support_case "Support case"   a customer support case is behind it
    manual       "Manual"         a person filed it
    (otherwise)  "Unclassified"

``channels`` config (all optional; the defaults are generic words only):
    values:               {alarm: [...], support_case: [...], manual: [...]}  the ticket's own
                          channel field values (case-insensitive)
    alarm_markers:        [regex, ...]  description lines that mark an alarm-filed ticket
    support_case_pattern: regex with one group: a support case number in the description, read
                          only from sources listed in ``support_case_sources``
    support_case_phrases: [regex, ...]  description openings that mark a customer report
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Mapping, Optional

ALARM = "Alarm-filed"
SUPPORT = "Support case"
MANUAL = "Manual"
UNCLASSIFIED = "Unclassified"
CHANNELS = (ALARM, SUPPORT, MANUAL, UNCLASSIFIED)
#: Filings a person made: the ones whose reported symptom can attribute customer impact.
HUMAN = frozenset({SUPPORT, MANUAL})

DEFAULT_VALUES: dict[str, tuple[str, ...]] = {
    "alarm": ("alarm", "alert", "monitoring", "automated"),
    "support_case": ("support case", "customer support", "support"),
    "manual": ("manual", "human"),
}
_NAMES = {"alarm": ALARM, "support_case": SUPPORT, "manual": MANUAL}
MAX_PATTERN = 300
#: An org pattern runs on at most this much of a field (timeout-free backtracking bound: a
#: pathological pattern on 2,000 characters stays small), and on nothing else.
MAX_INPUT = 2000


def _patterns(values: Any) -> list[str]:
    return [str(v) for v in (values or []) if isinstance(v, str) and 0 < len(v) <= MAX_PATTERN]


def validate(config: Any) -> None:
    """A ``channels`` block, checked (raises ValueError)."""
    if config is None:
        return
    if not isinstance(config, Mapping):
        raise ValueError("channels must be an object")
    values = config.get("values") or {}
    if not isinstance(values, Mapping) or set(values) - set(_NAMES) or any(
            not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v)
            for v in values.values()):
        raise ValueError("channels.values maps alarm, support_case or manual to lists of names")
    for key in ("alarm_markers", "support_case_phrases"):
        items = config.get(key) or []
        if not isinstance(items, list):
            raise ValueError(f"channels.{key} is a list of patterns")
        for item in items:
            _compile(item, key)
    pattern = config.get("support_case_pattern")
    if pattern:
        if _compile(pattern, "support_case_pattern").groups != 1:
            raise ValueError("channels.support_case_pattern needs exactly one group: the number")


@lru_cache(maxsize=256)
def _compiled(pattern: str) -> "re.Pattern[str]":
    return re.compile(pattern, re.I | re.M)


def _compile(pattern: Any, key: str) -> "re.Pattern[str]":
    if not isinstance(pattern, str) or not 0 < len(pattern) <= MAX_PATTERN:
        raise ValueError(f"channels.{key}: a pattern is 1-{MAX_PATTERN} characters")
    try:
        return _compiled(pattern)
    except re.error as error:
        raise ValueError(f"channels.{key}: not a valid pattern: {error}") from None


def _usable(pattern: Any) -> Optional["re.Pattern[str]"]:
    """An org pattern ready to run, or None: too long or not compiling is rejected, never run."""
    try:
        return _compile(pattern, "pattern")
    except ValueError:
        return None


def _field(text: Any) -> str:
    return str(text or "")[:MAX_INPUT]


def support_case_number(description: str, config: Optional[Mapping[str, Any]]) -> str:
    """The support case number in a description, by the org's own pattern (none by default)."""
    rx = _usable((config or {}).get("support_case_pattern"))
    if rx is None or rx.groups != 1:
        return ""
    got = rx.search(_field(description))
    return got[1] if got else ""


def classify(description: str, channel: str, support_case: str = "",
             config: Optional[Mapping[str, Any]] = None) -> str:
    """The filing channel of one ticket: its own channel value first, then a support case
    reference, then the org's description markers."""
    config = config or {}
    value = (channel or "").strip().casefold()
    values = {k: {v.casefold() for v in (config.get("values") or {}).get(k, DEFAULT_VALUES[k])}
              for k in _NAMES}
    for key in ("alarm", "support_case", "manual"):
        if value and value in values[key]:
            return _NAMES[key]
    if (support_case or "").strip():
        return SUPPORT
    text = _field(description)
    for key, name in (("alarm_markers", ALARM), ("support_case_phrases", SUPPORT)):
        for p in _patterns(config.get(key)):
            rx = _usable(p)
            if rx is not None and rx.search(text):
                return name
    return UNCLASSIFIED
