"""Facts a model provider has actually recorded, shown before a prompt runs.

A run does not start until region, log retention, and whether the provider may
train have been shown for that prompt. A fact nobody recorded is the word
"unknown". This module does not keep a catalog, and it does not guess.
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import text

from .core import make_id, stable_dedupe_key

UNKNOWN = "unknown"
FACT_KEYS = ("region", "log_retention", "may_train")
_MISSING = object()
_YES = frozenset({"yes", "true"})
_NO = frozenset({"no", "false"})


class ProviderTermsError(Exception):
    """A provider-terms request that cannot be done as asked."""


class TermsNotShown(ProviderTermsError):
    """The three facts are not on screen, so the prompt must not run."""

    def __init__(self) -> None:
        super().__init__(
            "Region, log retention, and whether the provider may train are not shown yet."
        )


class DisclosureMissing(ProviderTermsError):
    """No disclosure matches that id on this project."""

    def __init__(self) -> None:
        super().__init__("No disclosure with that id.")


def _project(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if not text or len(text) > 200:
        raise ValueError("Name the project.")
    return text


def _provider(value: Any) -> tuple[str, str]:
    text = " ".join(str(value or "").split())
    if not text or len(text) > 80:
        raise ValueError("Name the provider.")
    return text, text.casefold()


def _prompt(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if not text or len(text) > 8000:
        raise ValueError("Write the prompt.")
    return text


def _text_fact(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("That fact must be words.")
    text = " ".join(value.split())
    if not text or text.lower() == UNKNOWN:
        return None
    if len(text) > 160:
        raise ValueError("That fact is too long.")
    return text


def _train_fact(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if not isinstance(value, str):
        raise ValueError("may_train must be yes or no.")
    text = " ".join(value.split()).lower()
    if not text or text == UNKNOWN:
        return None
    if text in _YES:
        return "yes"
    if text in _NO:
        return "no"
    raise ValueError("may_train must be yes or no.")


class ProviderTerms:
    """Recorded facts, the disclosure that shows them, and the one run they allow.

    ALL OF IT IS IN THE DATABASE (BOSSAPP-1642): the facts (provider_terms_facts), each
    disclosure with its shown flag, dedupe key and the one run it allowed
    (provider_terms_disclosures). A disclosure made on one API worker is shown and run on
    another, and a repeat on any worker is deduped by the database: one statement each."""

    def __init__(self, db: Any = None) -> None:
        self._db = db

    def _tx(self):
        from ..shared_state import _connection

        return _connection(self._db)

    def reset(self) -> None:
        with self._tx() as c:
            c.execute(text("DELETE FROM provider_terms_disclosures"))
            c.execute(text("DELETE FROM provider_terms_facts"))

    def record(
        self,
        project_id: str,
        provider: str,
        *,
        region: Any = _MISSING,
        log_retention: Any = _MISSING,
        may_train: Any = _MISSING,
    ) -> dict[str, str]:
        """Store only the facts the caller passed. An omitted fact is left alone."""
        project = _project(project_id)
        display, key = _provider(provider)
        updates: dict[str, Optional[str]] = {}
        if region is not _MISSING:
            updates["region"] = _text_fact(region)
        if log_retention is not _MISSING:
            updates["log_retention"] = _text_fact(log_retention)
        if may_train is not _MISSING:
            updates["may_train"] = _train_fact(may_train)
        sets = ", ".join(["provider = EXCLUDED.provider"]
                         + [f"{name} = EXCLUDED.{name}" for name in updates])
        cols = ["project_id", "provider_key", "provider", *updates]
        with self._tx() as c:
            c.execute(text(
                f"INSERT INTO provider_terms_facts ({', '.join(cols)}) VALUES "
                f"({', '.join(':' + n for n in cols)}) "
                f"ON CONFLICT (project_id, provider_key) DO UPDATE SET {sets}"),
                {"project_id": project, "provider_key": key, "provider": display, **updates})
            return self._facts_in(c, project, key)

    def facts(self, project_id: str, provider: str) -> dict[str, str]:
        project = _project(project_id)
        _display, key = _provider(provider)
        with self._tx() as c:
            return self._facts_in(c, project, key)

    def disclose(self, project_id: str, provider: str, prompt: str) -> dict[str, Any]:
        """Snapshot the three facts for this prompt. Does not start a run."""
        project = _project(project_id)
        display, key = _provider(provider)
        text_ = _prompt(prompt)
        with self._tx() as c:
            facts = self._facts_in(c, project, key)
            stored = c.execute(text("SELECT provider FROM provider_terms_facts WHERE project_id = :p "
                                    "AND provider_key = :k"), {"p": project, "k": key}).scalar()
            if stored:
                display = stored
            dedupe = stable_dedupe_key(
                "provider_terms_disclosure",
                project,
                key,
                text_,
                facts["region"],
                facts["log_retention"],
                facts["may_train"],
            )
            c.execute(text(
                "INSERT INTO provider_terms_disclosures (id, project_id, provider, provider_key, "
                "prompt, region, log_retention, may_train, dedupe) VALUES (:i, :p, :d, :k, :t, "
                ":region, :retention, :train, :dedupe) ON CONFLICT (dedupe) DO NOTHING"),
                {"i": make_id("ptd"), "p": project, "d": display, "k": key, "t": text_,
                 "region": facts["region"], "retention": facts["log_retention"],
                 "train": facts["may_train"], "dedupe": dedupe})
            row = c.execute(text("SELECT * FROM provider_terms_disclosures WHERE dedupe = :d"),
                            {"d": dedupe}).mappings().one()
            return self._public(row)

    def mark_shown(self, project_id: str, disclosure_id: str) -> dict[str, Any]:
        """The three facts were put on screen. A run may start after this."""
        project = _project(project_id)
        with self._tx() as c:
            row = self._owned(c, project, disclosure_id, lock=True)
            self._require_facts(row)
            row = c.execute(text("UPDATE provider_terms_disclosures SET shown = true WHERE id = :i "
                                 "RETURNING *"), {"i": row["id"]}).mappings().one()
            return self._public(row)

    def start_run(self, project_id: str, disclosure_id: str) -> dict[str, Any]:
        """Start the prompt once, and only after the three facts were shown."""
        import json

        project = _project(project_id)
        with self._tx() as c:
            row = self._owned(c, project, disclosure_id, lock=True)
            if not row["shown"]:
                raise TermsNotShown()
            self._require_facts(row)
            if row["run"] is not None:
                repeat = dict(row["run"] if isinstance(row["run"], dict) else json.loads(row["run"]))
                repeat["deduped"] = True
                return repeat
            run = {
                "run_id": make_id("ptr"),
                "disclosure_id": row["id"],
                "project_id": project,
                "provider": row["provider"],
                "prompt": row["prompt"],
                "region": row["region"],
                "log_retention": row["log_retention"],
                "may_train": row["may_train"],
                "started": True,
                "deduped": False,
                "vendor_called": False,
            }
            c.execute(text("UPDATE provider_terms_disclosures SET run = CAST(:r AS jsonb) "
                           "WHERE id = :i AND run IS NULL"),
                      {"i": row["id"], "r": json.dumps(run)})
            return dict(run)

    def _facts_in(self, c: Any, project: str, key: str) -> dict[str, str]:
        row = c.execute(text("SELECT region, log_retention, may_train FROM provider_terms_facts "
                             "WHERE project_id = :p AND provider_key = :k"),
                        {"p": project, "k": key}).mappings().first() or {}
        return {
            "region": row.get("region") or UNKNOWN,
            "log_retention": row.get("log_retention") or UNKNOWN,
            "may_train": row.get("may_train") or UNKNOWN,
        }

    def project_of(self, disclosure_id: str) -> Optional[str]:
        """The project a disclosure was shown in (None: no such disclosure). The central
        confinement (identity.object_kinds) asks this before a handler reads the row."""
        with self._tx() as c:
            return c.execute(text("SELECT project_id FROM provider_terms_disclosures WHERE id = :i"),
                             {"i": str(disclosure_id or "").strip()}).scalar()

    def _owned(self, c: Any, project: str, disclosure_id: str, *, lock: bool = False) -> dict[str, Any]:
        row = c.execute(text("SELECT * FROM provider_terms_disclosures WHERE id = :i"
                             + (" FOR UPDATE" if lock else "")),
                        {"i": str(disclosure_id or "").strip()}).mappings().first()
        if row is None or row["project_id"] != project:
            raise DisclosureMissing()
        return dict(row)

    def _require_facts(self, row: Any) -> None:
        for key in FACT_KEYS:
            value = row.get(key)
            if not isinstance(value, str) or not value.strip():
                raise TermsNotShown()

    def _public(self, row: Any) -> dict[str, Any]:
        return {
            "disclosure_id": row["id"],
            "project_id": row["project_id"],
            "provider": row["provider"],
            "prompt": row["prompt"],
            "region": row["region"],
            "log_retention": row["log_retention"],
            "may_train": row["may_train"],
            "shown": bool(row["shown"]),
        }


#: A handle, not a store: every ProviderTerms reads and writes the same tables.
_TERMS = ProviderTerms()


def get_terms() -> ProviderTerms:
    return _TERMS


def reset_provider_terms() -> None:
    _TERMS.reset()
