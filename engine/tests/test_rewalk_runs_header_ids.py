"""UI re-walk 2026-12-08 on the project page and Runs, without a database.

N-7  the header said "Working" while every run was Stalled, Waiting or Failed: overview.
     status_label_of says Working only while a row's one status (`shown`) is running.
P-5  the Last good run had no "Code at <sha>": runs.code_of picks the merged sha (its merge
     decision, else the merged PR's own record), else the build's head, never a guess.
P-9  raw `crun_…` ids in a step's sentence ("Pilot: no_authority: build crun_…"): every row
     sentence passes plain_words.plain_ids (the same rule as the console's tidyIds).
"""
from boss_engine.services import plain_words
from boss_engine.services.project_experience import overview, runs, work


def _row(key: str, source: str = "workflow_run") -> dict:
    return {"source": source, "shown": {"key": key}}


def test_the_header_says_working_only_while_a_run_moves():
    label = overview.status_label_of
    assert label("working", [_row("running"), _row("stalled")]) == "Working"
    assert label("working", [_row("stalled"), _row("waiting"), _row("failed")]) == "Waiting on you"
    assert label("working", [_row("stalled"), _row("stalled")]) == "Stalled"
    assert label("working", [_row("failed")]) == "Idle"
    # Planned and ticket rows carry no `shown`: they never make a project Working.
    assert label("working", [{"source": "plan", "state": "planned"}]) == "Idle"
    # The onboarding row is setup, not work.
    assert label("working", [_row("running", "onboarding")]) == "Idle"
    # Any other stage keeps its own label.
    assert label("staging", [_row("failed")]) == "On staging"


def test_the_last_good_run_names_the_code_it_left():
    build = {"id": "crun_1", "decision_id": "dec_1", "head_sha": "b" * 40}
    assert runs.code_of(build, {"dec_1": "a" * 40}, None) == ("a" * 40, "merged")
    # No merge decision on record, but the row's merged PR says its sha.
    assert runs.code_of({**build, "decision_id": None}, {}, {"number": 1, "sha": "c" * 40}) == ("c" * 40, "merged")
    # Merged outside BOSS (or not yet): the commit the build left on its branch.
    assert runs.code_of({**build, "decision_id": None}, {}, {"number": 1, "sha": None}) == ("b" * 40, "built")
    assert runs.code_of(None, {}, {"number": 1, "sha": "d" * 40}) == ("d" * 40, "merged")
    assert runs.code_of(None, {}, None) == (None, None)


def test_a_merged_pr_link_carries_the_sha_it_was_merged_as():
    members = [{"created_at": "2026-12-01T00:00:00+00:00", "merged_sha": "e" * 40,
                "pull_request_url": "https://github.com/o/r/pull/1", "pull_request_number": 1}]
    assert work._merge_links(members, None)["merged_pr"]["sha"] == "e" * 40


NOTE = ("Pilot: no_authority: build crun_ad50ce9f01e14534b230 and its entire lineage back to "
        "crun_de5396b5a6b04224a158 were started by BOSS")


def test_no_raw_run_id_reaches_a_sentence():
    said = plain_words.plain_sentence(NOTE)
    assert said == ("Pilot: no authority: build ad50ce9f and its entire lineage back to "
                    "build de5396b5 were started by BOSS")
    assert plain_words.leaks(NOTE) == ["run id"] and plain_words.leaks(said) == []
    # A link or a branch keeps its id (the tooltip and the href need it).
    assert "?build=crun_ad50ce9f01e14534b230" in plain_words.plain_sentence("see ?build=crun_ad50ce9f01e14534b230")
    assert "boss/code/crun_ad50ce9f01e1" in plain_words.plain_sentence("on boss/code/crun_ad50ce9f01e1")
    assert plain_words.plain_sentence("waits on wfr_1234abcd99ef") == "waits on run 1234abcd"


def test_every_row_sentence_passes_the_one_pass():
    row = {"label": "x", "title": "x", "detail": NOTE, "why": {"words": NOTE},
           "steps": [{"id": "deploy", "sub": NOTE}], "stages": [{"key": "ship", "sub": NOTE}]}
    work._in_plain_words([row])
    for said in (row["detail"], row["why"]["words"], row["steps"][0]["sub"], row["stages"][0]["sub"]):
        assert "crun_" not in said and "no_authority" not in said
