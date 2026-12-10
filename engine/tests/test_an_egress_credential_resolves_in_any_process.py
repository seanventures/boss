"""A run's egress credential resolves in any process, not only the one that registered it
(BOSSAPP-1642, 2026-12-10).

identity/runs._EGRESS kept each credential's verified egress claims in the memory of the process
that registered them: a second egress process, or an API worker serving egress in-process, refused
the run's git traffic with `egress_not_registered`. The verified claims (never the token) are on the
credential's row now (identity_egress_credentials.egress_claims).

Here THIS process starts the run (and registers its egress token); a SEPARATE interpreter
(multiprocessing spawn: its own memory, the same database) resolves the credential, sees it die
when the run ends, and a credential whose claims were never registered is still refused.
"""
from __future__ import annotations

import multiprocessing as mp

import pytest
from sqlalchemy import text

from boss_engine.identity import runs
from boss_engine.identity.delegation import AUD_EGRESS

from ._identity_agents_support import build_env, install_github, start


def resolve_elsewhere(credential: str, answers) -> None:
    """Runs in ANOTHER process: resolve the credential from the database alone."""
    import importlib

    from boss_engine.identity import runs as other_runs, tokens

    support = importlib.import_module(__name__.rpartition(".")[0] + "._identity_agents_support")
    engine = support.make_engine()
    try:
        with engine.begin() as db:
            answers.put(("ok", other_runs.resolve_egress(credential, db=db).jti))
    except tokens.TokenError as error:
        answers.put(("refused", error.reason))
    except Exception as error:  # noqa: BLE001 — the test reads it
        answers.put(("error", f"{type(error).__name__}: {error}"))


def _in_another_process(credential: str):
    ctx = mp.get_context("spawn")
    answers = ctx.Queue()
    proc = ctx.Process(target=resolve_elsewhere, args=(credential, answers), daemon=True)
    proc.start()
    try:
        return answers.get(timeout=120)
    finally:
        proc.join(timeout=10)


@pytest.fixture()
def env(monkeypatch):
    return build_env(monkeypatch)


def test_a_credential_registered_here_resolves_in_another_process(env, monkeypatch):
    install_github(monkeypatch, env)
    g = env.grant(agents=(env.forge,), children=(), repos=("acme/web",))
    shim = start(env, g.id, agent=env.forge, run="run_ct:crun_egress_mp", repos=("acme/web",))
    assert runs.__dict__.get("_EGRESS") is None, "no claims are kept in memory"
    got = _in_another_process(shim.egress_credential)
    assert got == ("ok", shim.tokens[AUD_EGRESS].jti), got

    with env.db() as c:
        c.execute(text("UPDATE identity_egress_credentials SET egress_claims = NULL "
                       "WHERE run_id = :r"), {"r": "run_ct:crun_egress_mp"})
    assert _in_another_process(shim.egress_credential) == ("refused", "egress_not_registered")


def test_claims_of_an_older_token_never_resolve(env, monkeypatch):
    """Review round 4 (security): the row names the run's current egress jti; registered claims
    of another jti, however long that token still lives, are refused."""
    install_github(monkeypatch, env)
    g = env.grant(agents=(env.forge,), children=(), repos=("acme/web",))
    shim = start(env, g.id, agent=env.forge, run="run_ct:crun_egress_jti", repos=("acme/web",))
    with env.db() as c:
        assert runs.resolve_egress(shim.egress_credential, db=c).jti == shim.tokens[AUD_EGRESS].jti
    with env.db() as c:                       # renewal moved the row to a newer token
        c.execute(text("UPDATE identity_egress_credentials SET jti = 'jti_newer' WHERE run_id = :r"),
                  {"r": "run_ct:crun_egress_jti"})
    from boss_engine.identity import tokens

    with env.db() as c:
        with pytest.raises(tokens.TokenError) as refused:
            runs.resolve_egress(shim.egress_credential, db=c)
    assert refused.value.reason == "egress_not_registered"
