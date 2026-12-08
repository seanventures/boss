"""THE START FORM'S MERGE PROMISE IS THE MERGE CARD'S OWN ROUTE (video 2, round 3): the form
said "Merged automatically when checks pass" while the run waited at the merge card — dev
autonomy refused it (its checks were red). merge_answer_for asks autonomy_gate.route — the
function the runtime asks for the card — and says the condition it answers under."""
from boss_engine.services import autonomy_gate, workflow_asks


class _Point:
    def commit(self):
        pass

    def rollback(self):
        pass


class _Rows:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return self

    def first(self):
        return self.row


class _Conn:
    def __init__(self, row):
        self.row = row

    def begin_nested(self):
        return _Point()

    def execute(self, *a, **k):
        return _Rows(self.row)


ROW = {"full_name": "local_northgate-gateway/northgate-gateway", "default_branch": "main"}


def test_boss_merges_only_when_the_route_acts_and_says_the_condition(monkeypatch):
    seen = {}

    def route(conn, card, **k):
        seen["card"] = card
        return autonomy_gate.Route("act", "ask_prod_only", "a local repository on this machine")

    monkeypatch.setattr(autonomy_gate, "route", route)
    got = workflow_asks.merge_answer_for(_Conn(ROW), "p1")
    assert got["who"] == "boss"
    assert "a failing check waits for you" in got["says"]
    rec = seen["card"]["recommendation"]
    assert rec["action"] == "review_pull_request" and rec["pr_base"] == "main"
    assert autonomy_gate.rule_for(seen["card"]) is not None      # a classified merge card


def test_a_route_that_asks_is_yours_with_its_reason(monkeypatch):
    monkeypatch.setattr(autonomy_gate, "route", lambda *a, **k: autonomy_gate.Route(
        "ask", "explicit_stop", "this project's autonomy policy says ask in development"))
    got = workflow_asks.merge_answer_for(_Conn(ROW), "p1")
    assert got == {"who": "you", "says": "You approve the PR before it lands. This project's "
                                          "autonomy policy says ask in development."}


def test_no_repository_or_an_error_is_yours(monkeypatch):
    assert workflow_asks.merge_answer_for(_Conn(None), "p1") == {"who": "you"}

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(autonomy_gate, "route", boom)
    assert workflow_asks.merge_answer_for(_Conn(ROW), "p1") == {"who": "you"}


def test_the_reason_is_a_short_sentence_never_a_nested_bracket(monkeypatch):
    """Re-walk 3 Q-10: the reason was bracketed inside the promise, and an unknown production
    verdict brought its own brackets, so the start form read "lands (BOSS could not tell whether
    this is production (where paramg/app's main ships is not set), so it is)"."""
    from boss_engine.services.production import _prod

    verdict = _prod("default_branch_ships_to", "nobody has said where paramg/app's main ships",
                    known=False)
    for answer in ("ask", "act"):
        monkeypatch.setattr(autonomy_gate, "route", lambda *a, _w=answer, **k: autonomy_gate.Route(
            _w, "ask_prod_only", verdict.words))
        says = workflow_asks.merge_answer_for(_Conn(ROW), "p1")["says"]
        assert "(" not in says and ")" not in says, says
        assert says.endswith("BOSS could not tell, so it treats this as production: nobody has "
                             "said where paramg/app's "
                             "main ships."), says
    assert workflow_asks.merge_reason("paramg/app ships to target t1") == "paramg/app ships to target t1"
    assert workflow_asks.merge_reason("a local repository on this machine.") == \
        "A local repository on this machine"
