"""Re-walk 4/5 R4-16: a decision learned into the graph is titled "<question>: <chosen>", and the
question part was ``question[:120]`` — cut mid-word ("…gets it going aga: steer") or on a comma
("…going again,: fix_app"). It is now cut at the last whole word with "…" (titles.word_cut).
Pure: no database."""
from __future__ import annotations

from boss_engine.services.knowledge import learning_writeback as lw

LONG = ("The build has failed its gates three times in a row and the agent keeps retrying a change, "
        "so now what gets it going again, and who decides")


def _decide(question: str, chosen: str = "steer") -> dict:
    out = lw._plan_decide(None, "p", {"chosen": chosen, "reason": "it stalled", "evidence": ["log line"],
                                      "question": question})
    return out["items"][0]


def test_a_long_question_ends_on_a_whole_word_with_an_ellipsis():
    item = _decide(LONG)
    head, _, chosen = item["title"].rpartition(": ")
    assert chosen == "steer"
    assert head.endswith("…")
    assert len(head) < lw.QUESTION_IN_TITLE
    # Every word before the ellipsis is a whole word of the question.
    words = head[:-1].split()
    assert words == LONG.split()[:len(words)]
    assert not head[:-1].endswith((",", ";", ":"))
    # The full question is kept in the detail, uncut.
    assert item["detail"]["question"] == LONG


def test_a_cut_on_a_comma_drops_the_comma():
    q = "x" * 10 + " " + "going again, " + "y" * 200
    head = _decide(q)["title"].rpartition(": ")[0]
    assert ",…" not in head and ",:" not in _decide(q)["title"]


def test_a_short_question_is_whole_and_unchanged():
    assert _decide("Which branch should ship?")["title"] == "Which branch should ship?: steer"
    assert lw._question_part("Default branch") == "Default branch"


def test_spaces_are_collapsed_before_the_cut():
    q = "Should   the\nbuild   retry " * 10
    head = lw._question_part(q)
    assert "  " not in head and "\n" not in head and len(head) < lw.QUESTION_IN_TITLE
