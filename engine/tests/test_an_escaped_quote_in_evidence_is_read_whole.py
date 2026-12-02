"""Round 4 (live engine): the Acceptance Agent quoted YAML lines with their own escaped quotes —
`E4 (exit 0) "api_key_ref: \\"secret://…\\""` — and BOSS read the excerpt as `api_key_ref: \\`,
so a correct quote of `cat config/tenants/lumen-pay.yaml` was "not in E4's output" and the item
went unjudged. An escaped quote inside a quote is part of it."""
from boss_engine.services.acceptance import verdict

LOG = [{"id": "E4", "argv": ["cat", "config/tenants/lumen-pay.yaml"], "exit": 0, "plain": True,
        "tree_dirty": False,
        "stdout": '      api_key_ref: "secret://northgate/tenants/lumen-pay/api-key"\n'}]


def test_the_excerpt_keeps_its_escaped_quotes():
    why = 'evidence: E4 (exit 0) "api_key_ref: \\"secret://northgate/tenants/lumen-pay/api-key\\""'
    [claim] = verdict.exec_claims(why)
    assert claim["excerpt"] == 'api_key_ref: "secret://northgate/tenants/lumen-pay/api-key"'
    assert verdict.verify_command(claim, LOG) == (True, "")


def test_a_plain_quote_is_unchanged_and_a_misquote_still_fails():
    [ok] = verdict.exec_claims('E4 (exit 0) "secret://northgate/tenants/lumen-pay/api-key"')
    assert verdict.verify_command(ok, LOG)[0]
    [bad] = verdict.exec_claims('E4 (exit 0) "api_key: \\"sk_live_never_printed\\""')
    assert not verdict.verify_command(bad, LOG)[0]
