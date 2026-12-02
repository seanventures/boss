"""A config deliverable is proven by its own lines (video 2 chain, round 3, live engine): the
Acceptance Agent proved "every route has a rate limit" with `grep -n rate_limit
config/tenants/lumen-pay.yaml` on the clean tree and BOSS refused it ("grep is not a plain call
into the delivered work"), leaving four items unjudged and production blocked. A read-only read
of a TRACKED DATA file is evidence; code, untracked files and any reader that can run something
are not. A bare mention of another command ("E21 gives the same result") quotes nothing and is
not held against an item another citation proves."""
from boss_engine.services import workflow_catalogue as catalogue
from boss_engine.services.acceptance import calls, verdict

TREE = calls.Tree("/x", ["config/tenants/lumen-pay.yaml", "cmd/gwlint/main.go", "README.md"])


def test_reading_a_tracked_config_file_is_a_plain_call():
    for argv in (["grep", "-n", "rate_limit", "config/tenants/lumen-pay.yaml"],
                 ["grep", "-n", "-e", "api_key", "config/tenants/lumen-pay.yaml"],
                 ["cat", "-n", "config/tenants/lumen-pay.yaml"],
                 ["head", "-n", "40", "config/tenants/lumen-pay.yaml"]):
        assert calls.plain_call(argv, TREE) is None, argv


def test_code_untracked_files_and_running_readers_are_not():
    for argv in (["grep", "-n", "x", "cmd/gwlint/main.go"],          # code
                 ["grep", "-n", "x", "config/tenants/other.yaml"],    # not tracked
                 ["grep", "-n", "x", "README.md"],                    # a document
                 ["grep", "-r", "x", "config"],                       # a directory walk
                 ["grep", "x"],                                       # no file
                 ["rg", "--pre", "sh", "x", "config/tenants/lumen-pay.yaml"],
                 ["sed", "-n", "1p", "config/tenants/lumen-pay.yaml"],
                 ["awk", "1", "config/tenants/lumen-pay.yaml"]):
        assert calls.plain_call(argv, TREE) is not None, argv


def _cmd(ref, out, argv):
    return {"id": ref, "argv": argv, "cmd": " ".join(argv), "exit": 0, "stdout": out,
            "plain": True, "tree_dirty": False}


def test_a_bare_mention_beside_a_verified_citation_is_ignored(tmp_path):
    log = [_cmd("E10", "16: max_body_bytes: 1048576", ["grep", "-n", "max_body_bytes",
                                                         "config/tenants/lumen-pay.yaml"])]
    items = [{"n": 1, "id": "AC-1", "text": "Every route has a request-size cap"}]
    reply = ('AC-1: MET — evidence: E10 (exit 0) "16: max_body_bytes: 1048576" | E11 gives the '
             "same result")
    out = verdict.parse_exercised(reply, items, root=None, exec_log=log)
    assert out[0]["status"] == verdict.MET, out[0]


def test_a_misquoted_citation_still_unjudges_the_item(tmp_path):
    log = [_cmd("E10", "16: max_body_bytes: 1048576", ["grep", "-n", "x", "c.yaml"]),
           _cmd("E11", "17: rate_limit:", ["grep", "-n", "y", "c.yaml"])]
    items = [{"n": 1, "id": "AC-1", "text": "Every route has a request-size cap"}]
    reply = ('AC-1: MET — evidence: E10 (exit 0) "16: max_body_bytes: 1048576" | E11 (exit 0) '
             '"99: something it never printed"')
    out = verdict.parse_exercised(reply, items, root=None, exec_log=log)
    assert out[0]["status"] == verdict.UNJUDGED


def test_the_checklist_never_asks_for_a_list_of_nothing():
    first = catalogue.ONBOARDING_CHECKLIST[0]
    assert "none when the checker passes" in first
