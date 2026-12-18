"""Every place BOSS verifies a JWT refuses ``alg=none`` and HS/RS key confusion (security audit D-01).

Two forgeries, aimed at each verifier with a positive control beside them:

* ``alg=none``: a token with no signature at all.
* HS/RS confusion: a token "signed" with HS256 using the verifier's own RSA PUBLIC key (PEM, or the
  JWK JSON) as the HMAC secret. Anyone can build it, because the key is public.

Plus two guards on the class rather than the instances: PyJWT is at a release that refuses public-key
material as an HMAC secret on its own (>= 2.15.0), and every ``jwt.decode`` in the shipped code names
an explicit ``algorithms=`` allowlist (or is an explicit, signature-off peek).

No database, no network: JWKS fetches and key lookups are replaced with the test key.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

REPO = Path(__file__).resolve().parents[2]
KID = "k-test-1"

PRIV = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIV_PEM = PRIV.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption())
PUB_PEM = PRIV.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo)
PUB_JWK = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(PRIV.public_key())),
           "kid": KID, "use": "sig", "alg": "RS256"}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _seg(obj: dict) -> str:
    return _b64(json.dumps(obj, separators=(",", ":")).encode())


def _good(claims: dict, **header) -> str:
    return jwt.encode(claims, PRIV_PEM, algorithm="RS256", headers={"kid": KID, **header})


def _alg_none(claims: dict, **header) -> str:
    return f"{_seg({'alg': 'none', 'typ': 'JWT', 'kid': KID, **header})}.{_seg(claims)}."


def _hs_with_public(claims: dict, secret: bytes, **header) -> str:
    """HS256 over the token with ``secret`` (the public key) as the HMAC key, built by hand:
    PyJWT itself now refuses to sign this way."""
    signing_input = f"{_seg({'alg': 'HS256', 'typ': 'JWT', 'kid': KID, **header})}.{_seg(claims)}"
    sig = hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(sig)}"


PUBLIC_SECRETS = {"public_pem": PUB_PEM, "public_jwk_json": json.dumps(PUB_JWK).encode()}


def _forgeries(claims: dict, **header) -> dict[str, str]:
    out = {"alg_none": _alg_none(claims, **header)}
    for name, secret in PUBLIC_SECRETS.items():
        out[f"hs256_{name}"] = _hs_with_public(claims, secret, **header)
    return out


# ---- the library itself -------------------------------------------------------------------------

def test_pyjwt_is_at_the_release_that_fixes_the_key_confusion_advisories():
    version = tuple(int(p) for p in jwt.__version__.split(".")[:3])
    assert version >= (2, 15, 0), f"PyJWT {jwt.__version__} is below 2.15.0 (audit D-01)"


@pytest.mark.parametrize("name", sorted(PUBLIC_SECRETS))
def test_pyjwt_refuses_a_public_key_as_an_hmac_secret_even_when_hs256_is_allowed(name):
    """GHSA-ffc3-869f-jxw9 and friends: even a caller that wrongly lists HS256 cannot be fooled."""
    claims = {"sub": "x", "exp": int(time.time()) + 60}
    token = _hs_with_public(claims, PUBLIC_SECRETS[name])
    with pytest.raises(jwt.PyJWTError):
        jwt.decode(token, PUB_PEM, algorithms=["HS256", "RS256"])
    with pytest.raises(jwt.PyJWTError):
        jwt.decode(_alg_none(claims), PUB_PEM, algorithms=["RS256"])


# ---- every jwt.decode names its algorithms --------------------------------------------------------

def _decode_calls():
    for root in ("engine/boss_engine", "apps"):
        for path in sorted((REPO / root).rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if "/tests/" in rel or "/node_modules/" in rel or "/fixtures/" in rel:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ("decode", "decode_complete")
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "jwt"):
                    yield rel, node


def _signature_off(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "options" and isinstance(kw.value, ast.Dict):
            for k, v in zip(kw.value.keys, kw.value.values):
                if (isinstance(k, ast.Constant) and k.value == "verify_signature"
                        and isinstance(v, ast.Constant) and v.value is False):
                    return True
    return False


def test_every_jwt_decode_in_shipped_code_passes_an_explicit_algorithms_allowlist():
    calls = list(_decode_calls())
    assert len(calls) >= 8, "the scan found too few jwt.decode calls; has the layout moved?"
    missing = [f"{rel}:{call.lineno}" for rel, call in calls
               if not any(kw.arg == "algorithms" for kw in call.keywords) and not _signature_off(call)]
    assert not missing, f"jwt.decode without algorithms=[...]: {missing}"


# ---- services/oidc.py: the API's bearer-token authenticator ---------------------------------------

def _oidc(monkeypatch, algorithms: str):
    from boss_engine.config import Settings
    from boss_engine.services import oidc as oidc_mod

    settings = Settings()
    settings.oidc_enabled = True
    settings.oidc_issuer = "https://issuer.example.com"
    settings.oidc_audience = "boss-api"
    settings.oidc_jwks_url = "https://issuer.example.com/.well-known/jwks.json"
    settings.oidc_principal_claim = "boss_member_id"
    settings.oidc_allowed_algorithms = algorithms

    class Client:  # what PyJWKClient hands back: the IdP's PUBLIC key for the kid
        def get_signing_key_from_jwt(self, _token):
            return SimpleNamespace(key=PRIV.public_key())

    monkeypatch.setattr(oidc_mod, "jwks_client_for_url", lambda _url: Client())
    return oidc_mod, oidc_mod.OidcAuthenticator(settings)


def _bearer_claims() -> dict:
    return {"iss": "https://issuer.example.com", "aud": "boss-api", "sub": "s-1",
            "boss_member_id": "ceo", "exp": int(time.time()) + 300}


@pytest.mark.parametrize("configured", ["RS256,ES256", "HS256,RS256,none"])
def test_oidc_bearer_refuses_alg_none_and_hs_rs_confusion(monkeypatch, configured):
    oidc_mod, auth = _oidc(monkeypatch, configured)
    assert auth.verify_bearer_token(_good(_bearer_claims())).member_id == "ceo"
    for token in _forgeries(_bearer_claims()).values():
        with pytest.raises(oidc_mod.OidcAuthenticationError):
            auth.verify_bearer_token(token)


def test_oidc_configured_with_only_symmetric_or_none_algorithms_fails_closed(monkeypatch):
    oidc_mod, auth = _oidc(monkeypatch, "HS256,none")
    with pytest.raises(oidc_mod.OidcConfigurationError, match="asymmetric"):
        auth.verify_bearer_token(_good(_bearer_claims()))


# ---- identity/sso_oidc.py: "Sign in with your IdP" id_token and logout token -----------------------

def _sso(monkeypatch):
    from boss_engine.identity import sso_oidc

    monkeypatch.setattr(sso_oidc, "_jwks", lambda _uri, force=False: {"keys": [PUB_JWK]})
    provider = SimpleNamespace(protocol="oidc", client_id="boss-rp", issuer="https://idp.example.com",
                               allowed_algs=("RS256",), groups_claim=None, trust_idp_mfa=False,
                               preset="okta")
    return sso_oidc, provider


def test_sso_id_token_refuses_alg_none_and_hs_rs_confusion(monkeypatch):
    sso_oidc, provider = _sso(monkeypatch)
    now = int(time.time())
    claims = {"iss": provider.issuer, "aud": provider.client_id, "sub": "u-1", "iat": now,
              "exp": now + 300, "nonce": "n-1"}
    doc = {"jwks_uri": "https://idp.example.com/keys"}
    assert sso_oidc._verify_id_token(provider, doc, _good(claims), nonce="n-1").subject == "u-1"
    for token in _forgeries(claims).values():
        with pytest.raises(sso_oidc.SsoError):
            sso_oidc._verify_id_token(provider, doc, token, nonce="n-1")


# ---- oidc_provider: BOSS as an IdP (its own tokens, and private_key_jwt client assertions) ------

def test_oidc_provider_verify_own_refuses_alg_none_and_hs_rs_confusion(monkeypatch):
    from boss_engine.oidc_provider import keys, tokens
    from boss_engine.oidc_provider.util import OidcError

    kid = "oidc-test-1"
    monkeypatch.setattr(keys, "verification_key",
                        lambda _db, *, org_id, kid: ("RS256", PRIV.public_key()))
    now = int(time.time())
    claims = {"iss": "https://boss.example.com/o/1", "sub": "u-1", "iat": now, "exp": now + 300}
    kw = dict(org_id="org-1", issuer=claims["iss"], typ=tokens.TYP_ACCESS)
    good = jwt.encode(claims, PRIV_PEM, algorithm="RS256", headers={"kid": kid, "typ": tokens.TYP_ACCESS})
    assert tokens.verify_own(None, token=good, **kw)["sub"] == "u-1"
    for token in _forgeries(claims, kid=kid, typ=tokens.TYP_ACCESS).values():
        with pytest.raises(OidcError):
            tokens.verify_own(None, token=token, **kw)


def test_oidc_provider_client_assertion_refuses_alg_none_and_hs_rs_confusion():
    from boss_engine.oidc_provider import clients
    from boss_engine.oidc_provider.util import OidcError

    class Db:  # the jti replay table: every jti is new
        def execute(self, *_a, **_k):
            return SimpleNamespace(rowcount=1)

    client = {"id": "cl-1", "jwks": {"keys": [PUB_JWK]}}
    audiences = ("https://boss.example.com/o/1/token",)
    now = int(time.time())

    def claims():
        return {"iss": "cl-1", "sub": "cl-1", "aud": audiences[0], "exp": now + 60,
                "jti": uuid.uuid4().hex}

    clients._verify_assertion(Db(), client, _good(claims()), audiences)  # the control verifies
    for token in _forgeries(claims()).values():
        with pytest.raises(OidcError):
            clients._verify_assertion(Db(), client, token, audiences)


# ---- intake: Teams (Bot Framework) and Gmail (Pub/Sub push) bearer tokens ------------------------

def test_teams_intake_refuses_alg_none_and_hs_rs_confusion(monkeypatch):
    from boss_engine.connectors.intake.contract import IntakeConnection, RawRequest, VerifyRefused
    from boss_engine.connectors.intake.teams import adapter as teams_mod

    teams_mod.reset_jwks_cache()
    monkeypatch.setattr(teams_mod, "OIDC_FETCHER",
                        lambda url: {"jwks_uri": "https://login.botframework.com/.well-known/keys"}
                        if "openid" in url else {"keys": [PUB_JWK]})
    adapter = teams_mod.TeamsIntakeAdapter()
    conn = IntakeConnection("icn_t", "p_1", "teams", config={"app_id": "app-1"})
    now = time.time()
    claims = {"iss": "https://api.botframework.com", "aud": "app-1", "nbf": int(now) - 30,
              "exp": int(now) + 300}
    body = json.dumps({"type": "message", "id": "a-1"}).encode()

    def req(token):
        return RawRequest("POST", {"authorization": f"Bearer {token}"}, body)

    assert adapter.verify(conn, req(_good(claims)), now).scheme == "teams_oidc_jwt"
    for token in _forgeries(claims).values():
        with pytest.raises(VerifyRefused):
            adapter.verify(conn, req(token), now)
    teams_mod.reset_jwks_cache()


def test_gmail_intake_refuses_alg_none_and_hs_rs_confusion(monkeypatch):
    from boss_engine.connectors.intake.contract import IntakeConnection, RawRequest, VerifyRefused
    from boss_engine.connectors.intake.gmail import adapter as gmail_mod

    monkeypatch.setattr(gmail_mod, "JWKS_LOADER", lambda _c, _n: {"keys": [PUB_JWK]})
    adapter = gmail_mod.GmailIntakeAdapter()
    aud = "https://boss.example.com/v1/intake/gmail/push"
    conn = IntakeConnection("icn_g", "p_1", "gmail", config={"oidc_audience": aud})
    now = time.time()
    claims = {"iss": "https://accounts.google.com", "aud": aud, "exp": int(now) + 300,
              "email": "push@example.iam.gserviceaccount.com", "email_verified": True}
    body = json.dumps({"message": {"data": ""}}).encode()

    def req(token):
        return RawRequest("POST", {"authorization": f"Bearer {token}"}, body)

    def verified(token):
        try:
            adapter.verify(conn, req(token), now)
        except VerifyRefused as exc:
            return str(getattr(exc, "reason", exc))
        return "ok"

    assert verified(_good(claims)) == "ok"
    for token in _forgeries(claims).values():
        assert verified(token) in {"bad_signature", "unsupported_alg", "bad_token"}


# ---- the GitHub App's own JWT (signing side, services/github_app_adapter.py) --------------------

@pytest.mark.parametrize("escaped", [False, True])
def test_github_app_jwt_is_rs256_and_verifies_with_the_apps_public_key(escaped):
    """The App JWT BOSS sends to GitHub for an installation token: RS256 over the App's PKCS#8
    key (also as a one-line ``\\n``-escaped env value), iss = the App id, a <= 10 minute life."""
    from boss_engine.config import Settings
    from boss_engine.services.github_app_adapter import GitHubAppAdapter

    pem = PRIV_PEM.decode()
    settings = Settings()
    settings.github_app_id = "123456"
    settings.github_app_private_key = pem.replace("\n", "\\n") if escaped else pem
    token = GitHubAppAdapter(settings)._app_jwt()

    assert jwt.get_unverified_header(token)["alg"] == "RS256"
    claims = jwt.decode(token, PRIV.public_key(), algorithms=["RS256"])
    assert claims["iss"] == "123456"
    assert 0 < claims["exp"] - claims["iat"] <= 600
    with pytest.raises(jwt.PyJWTError):  # and never verifies as HMAC with that public key
        jwt.decode(token, PUB_PEM, algorithms=["HS256"])
