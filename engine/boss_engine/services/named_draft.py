"""A named draft of a published app (BOSSAPP-1245).

The draft has its own chat and its own preview. Opening one does not write a
commit and does not change the published URL. Git sync stays off.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Optional

_SLUG = re.compile(r"[^a-z0-9]+")
_DRAFT_HOST = "https://draft.boss.test"


class NamedDraftError(Exception):
    def __init__(self, message: str, code: str = "draft_refused") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class _Draft:
    name: str
    slug: str
    chat_id: str
    preview_url: str
    messages: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class DraftView:
    name: str
    chat_id: str
    preview_url: str
    messages: tuple[tuple[str, str], ...]
    published_url: str
    commits: tuple[str, ...]
    git_sync: bool = False
    commit_created: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "chat_id": self.chat_id,
            "preview_url": self.preview_url,
            "git_sync": self.git_sync,
            "commit_created": self.commit_created,
            "messages": [{"role": role, "text": text} for role, text in self.messages],
            "published_url": self.published_url,
            "commits": list(self.commits),
        }


class AppPress:
    """The published app. A draft may read it and must not write it."""

    def __init__(self, app_id: str, published_url: str,
                 commits: Sequence[str] = ()) -> None:
        key = str(app_id).strip()
        if not key:
            raise NamedDraftError("Name the app before opening a draft.", "app_required")
        self.app_id = key
        self.published_url = str(published_url or "").strip()
        self._commits = tuple(str(item) for item in commits)
        self._drafts: dict[str, _Draft] = {}
        self._stored = False

    @property
    def commits(self) -> tuple[str, ...]:
        return self._commits


#: Each app's press — its frozen published URL and commits, and its drafts with their chats —
#: lives in the database (shared_state, BOSSAPP-1641): a draft opened through one API worker
#: process is chatted in through another. A press built directly (AppPress(...)) stays a value.
_PRESS_KEY = "named_draft.press:"


def _stored(press: AppPress) -> dict[str, Any]:
    return {"published_url": press.published_url, "commits": list(press.commits),
            "drafts": {slug: {"name": d.name, "chat_id": d.chat_id, "preview_url": d.preview_url,
                              "messages": [list(m) for m in d.messages]}
                       for slug, d in press._drafts.items()}}


def _loaded(app_id: str, raw: Any) -> AppPress:
    raw = raw if isinstance(raw, dict) else {}
    press = AppPress(app_id, str(raw.get("published_url") or ""), raw.get("commits") or ())
    for slug, d in (raw.get("drafts") or {}).items():
        press._drafts[slug] = _Draft(name=d["name"], slug=slug, chat_id=d["chat_id"],
                                     preview_url=d["preview_url"],
                                     messages=[tuple(m) for m in d.get("messages") or []])
    press._stored = True
    return press


def clear_named_drafts() -> None:
    from .. import shared_state

    shared_state.forget_prefix(_PRESS_KEY)


def press_for(app_id: str, published_url: str,
              commits: Optional[Sequence[str]] = None) -> AppPress:
    """First registration freezes the published URL and the commit list.

    A later open that sends another URL or another commit is ignored. Creating
    a draft is not a publish and not a git sync.
    """
    from .. import shared_state

    key = str(app_id).strip()
    if not key:
        raise NamedDraftError("Name the app before opening a draft.", "app_required")
    kept = shared_state.first(_PRESS_KEY + key,
                              _stored(AppPress(key, published_url, commits or ())))
    return _loaded(key, kept)


def peek_press(app_id: str) -> Optional[AppPress]:
    from .. import shared_state

    key = str(app_id).strip()
    kept = shared_state.get(_PRESS_KEY + key)
    return _loaded(key, kept) if kept else None


def _change(press: AppPress, edit: Any) -> Any:
    """Apply `edit(press)` to the stored press under its row lock (or to the value itself for a
    press that is not stored); returns what `edit` returned."""
    if not getattr(press, "_stored", False):
        return edit(press)
    from .. import shared_state

    out: list[Any] = []

    def change(current: Any) -> Any:
        fresh = _loaded(press.app_id, current)
        out.append(edit(fresh))
        press._drafts = fresh._drafts
        return _stored(fresh)
    shared_state.mutate(_PRESS_KEY + press.app_id, change)
    return out[0]


def _slug(name: str) -> str:
    cleaned = str(name or "").strip()
    slug = _SLUG.sub("-", cleaned.lower()).strip("-")
    slug = slug[:80].strip("-")
    if not slug:
        raise NamedDraftError("Name the draft before opening it.", "draft_name_required")
    return slug


def _preview(app_id: str, slug: str, published_url: str) -> str:
    url = f"{_DRAFT_HOST}/{app_id}/{slug}"
    if url == published_url.strip().rstrip("/"):
        return f"{url}/proof"
    return url


def _view(press: AppPress, draft: _Draft) -> DraftView:
    return DraftView(
        name=draft.name,
        chat_id=draft.chat_id,
        preview_url=draft.preview_url,
        messages=tuple(draft.messages),
        published_url=press.published_url,
        commits=press.commits,
        git_sync=False,
        commit_created=False,
    )


def open_named_draft(press: AppPress, name: str) -> DraftView:
    """Open `name` on `press`. Does not assign commits or the published URL."""
    slug = _slug(name)

    def edit(p: AppPress) -> DraftView:
        draft = p._drafts.get(slug)
        if draft is None:
            draft = _Draft(
                name=str(name).strip(),
                slug=slug,
                chat_id=f"chat_{p.app_id}_{slug}",
                preview_url=_preview(p.app_id, slug, p.published_url),
            )
            p._drafts[slug] = draft
        return _view(p, draft)
    return _change(press, edit)


def post_draft_chat(press: AppPress, name: str, text: str) -> DraftView:
    """Append one line to that draft's chat. Still no commit and no publish."""
    slug = _slug(name)
    line = str(text or "").strip()

    def edit(p: AppPress) -> DraftView:
        draft = p._drafts.get(slug)
        if draft is None:
            raise NamedDraftError("Open the draft before chatting.", "draft_not_open")
        if not line:
            raise NamedDraftError("Write a line before sending it.", "draft_line_required")
        draft.messages.append(("operator", line))
        return _view(p, draft)
    return _change(press, edit)
