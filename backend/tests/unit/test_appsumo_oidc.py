"""Exercise the buyer proof exchange with local keys and a closed HTTP transport."""
import base64
import hashlib
import secrets
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from app.core.config import Settings
from app.domain.services.appsumo import oidc
from app.domain.services.appsumo.licenses import DealError, fingerprint


@pytest.fixture(scope="module")
def signer():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _client(**overrides):
    config = dict(
        frontend_url="https://app.example.invalid", api_base_url="https://api.example.invalid/",
        appsumo_client_id="example", appsumo_client_secret=SecretStr(secrets.token_urlsafe(24)),
        appsumo_product_id=39,
    )
    return oidc.Client.configured(Settings(_env_file=None, **{**config, **overrides}))


def _jwk(signer):
    public = jwt.algorithms.RSAAlgorithm.to_jwk(signer.public_key(), as_dict=True)
    return {**public, "kid": "sample", "alg": "RS256", "use": "sig"}


def _identity(signer, nonce, *, headers=None, changes=None):
    now = int(time.time())
    claims = dict(iss=oidc.ISSUER, aud="example", sub="abcdefghijklmnopqrstuvwxyz",
                  iat=now, exp=now + 300, nonce=nonce, email="untrusted@example.invalid")
    return jwt.encode({**claims, **(changes or {})}, signer, algorithm="RS256",
                      headers={"kid": "sample", **(headers or {})})


@pytest.mark.parametrize("overrides", [
    {"frontend_url": "http://example.invalid"},
    {"frontend_url": "https://example.invalid?foo=1"},
    {"frontend_url": "https://example.invalid/path"},
    {"api_base_url": "https://example.invalid@other.invalid"},
    {"api_base_url": "https://example.invalid:8888"},
    {"appsumo_client_secret": None},
    {"appsumo_client_id": "  "},
    {"appsumo_product_id": None},
    {"cors_origins": ["https://other.invalid"]},
])
def test_only_explicit_https_origins_and_complete_configuration(overrides):
    with pytest.raises(DealError, match="configuration"):
        _client(**overrides)


@pytest.mark.parametrize("ticket", ["", "foo&state=other", "a+b", "/", "å", "a" * 257, "a\n"])
def test_only_opaque_redeem_tickets(ticket):
    with pytest.raises(DealError, match="invalid_start"):
        oidc.validate_start(oidc.ISSUER, ticket)


class Pending:
    def __init__(self):
        self.rows = set()

    async def execute(self, sql, *args):
        if "appsumo_begin_signin" in sql:
            self.rows.add(args)

    async def fetchval(self, sql, *args):
        if "appsumo_take_signin" in sql and args in self.rows:
            self.rows.remove(args)
            return True
        return False


@pytest.mark.asyncio
async def test_one_time_state_pkce_and_nonce_are_specific_to_each_browser():
    client, db = _client(), Pending()
    ticket = "a_B-" * 64
    first = await oidc.begin(db, client, oidc.ISSUER, ticket)
    second = await oidc.begin(db, client, oidc.ISSUER, ticket)
    target = urlsplit(first.url)
    assert target.scheme + "://" + target.netloc + target.path == oidc.ISSUER + "/authorize"
    params = parse_qs(target.query)
    assert params["appsumo_redemption"] == [ticket]
    assert params["redirect_uri"] == ["https://api.example.invalid/api/v1/auth/appsumo/callback"]
    assert params["scope"] == ["openid email profile appsumo:licenses"]
    assert params["code_challenge_method"] == ["S256"]
    assert params["response_type"] == ["code"]
    for field in ("state", "nonce", "code_challenge"):
        assert params[field] != parse_qs(urlsplit(second.url).query)[field]
    state = params["state"][0]
    for bad in (("https://other.invalid", state, first.cookie),
                (oidc.ISSUER, state, second.cookie),
                (oidc.ISSUER, state, ""),
                (oidc.ISSUER, "z" * 43, first.cookie)):
        with pytest.raises(DealError, match="invalid_state"):
            await oidc.consume(db, *bad)
    verifier, nonce = await oidc.consume(db, oidc.ISSUER, state, first.cookie)
    assert nonce == params["nonce"][0]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert challenge == params["code_challenge"][0]
    assert verifier not in first.url and client.client_proof not in first.url and client.client_proof not in repr(client)
    with pytest.raises(DealError, match="invalid_state"):
        await oidc.consume(db, oidc.ISSUER, state, first.cookie)


@pytest.mark.parametrize("change", [
    {"iss": "https://other.invalid"}, {"aud": "other"}, {"aud": ["example", "other"]},
    {"azp": "other"}, {"nonce": "other"}, {"sub": None}, {"sub": "email@example.invalid"},
    {"nonce": None}, {"nonce": "ñ"}, {"iat": int(time.time()) + 600},
    {"iat": 1}, {"exp": 1}, {"exp": int(time.time()) + 7200}, {"iat": True}, {"exp": "soon"},
])
def test_invalid_identity_claims_never_issue_proof(signer, change):
    identity = _identity(signer, "our-nonce", changes=change)
    with pytest.raises(DealError, match="invalid_identity"):
        oidc._subject(identity, {"keys": [_jwk(signer)]}, "example", "our-nonce")


def test_reject_unknown_or_ambiguous_signers_and_wrong_algorithm(signer):
    signer_record = _jwk(signer)
    signed = _identity(signer, "ok")
    for keys in ([], [signer_record, signer_record], [{"kid": "other"}], [{**signer_record, "use": "enc"}],
                 [{**signer_record, "alg": "ES256"}], [{**signer_record, "key_ops": ["encrypt"]}]):
        with pytest.raises(DealError, match="invalid_identity"):
            oidc._subject(signed, {"keys": keys}, "example", "ok")
    for identity in ("invalid", _identity(signer, "ok", headers={"jku": "https://other.invalid"}),
                  jwt.encode({}, secrets.token_bytes(32), algorithm="HS256", headers={"kid": "sample"}),
                  _identity(rsa.generate_private_key(public_exponent=65537, key_size=2048), "ok")):
        with pytest.raises(DealError, match="invalid_identity"):
            oidc._subject(identity, {"keys": [signer_record]}, "example", "ok")


@pytest.mark.asyncio
async def test_confidential_exchange_does_not_forward_client_secret_or_log_a_key(signer):
    client, license_key = _client(), str(uuid4())
    code, verifier, nonce = (secrets.token_urlsafe(32) for _ in range(3))
    calls = []

    def handle(request):
        target = str(request.url)
        calls.append(target)
        assert client.client_proof not in target and code not in target and verifier not in target
        if target == oidc.ISSUER + "/token":
            assert request.method == "POST"
            assert request.headers["authorization"].startswith("Basic ")
            fields = parse_qs(request.content.decode())
            assert fields == dict(grant_type=["authorization_code"], code=[code], code_verifier=[verifier],
                                  redirect_uri=[client.redirect_uri])
            return httpx.Response(200, json={
                "scope": "openid appsumo:licenses", "id_token": _identity(signer, nonce),
                "appsumo_redemption": {"license_key": license_key, "tier": 2, "status": "active", "product_id": 39},
            })
        assert target == oidc.ISSUER + "/jwks" and request.method == "GET"
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"keys": [{"kid": "old"}, _jwk(signer)]})

    proof = await oidc.exchange(client, code, verifier, nonce, transport=httpx.MockTransport(handle))
    assert len(calls) == 2
    assert (proof.reference, proof.subject, proof.tier) == (fingerprint(license_key), "abcdefghijklmnopqrstuvwxyz", 2)
    assert license_key not in repr(proof) and proof.subject not in repr(proof)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"product_id": 40}, {"status": "inactive"}, {"tier": 0}, {"tier": True}, {"license_key": "bad"}, None,
])
async def test_wrong_product_inactive_unrelated_and_missing_license(signer, bad):
    def handle(request):
        if request.url.path.endswith("/jwks"):
            return httpx.Response(200, json={"keys": [_jwk(signer)]})
        proof = dict(product_id=39, license_key=str(uuid4()), tier=2, status="active")
        return httpx.Response(200, json={
            "scope": "openid appsumo:licenses", "id_token": _identity(signer, "nonce"),
            "appsumo_redemption": None if bad is None else {**proof, **bad},
        })

    with pytest.raises(DealError):
        await oidc.exchange(_client(), "a", "v", "nonce", transport=httpx.MockTransport(handle))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 301, 307, 400, 401, 403, 429, 500])
async def test_no_redirects_or_partial_responses(status):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(status, headers={"Location": "https://other.invalid/"}, json={"scope": "openid"})

    with pytest.raises(DealError):
        await oidc.exchange(_client(), "a", "v", "n", transport=httpx.MockTransport(handle))
    assert len(calls) == 1 and str(calls[0].url) == oidc.ISSUER + "/token"


def _signout(signer, *, changes=None, headers=None, omit=()):
    now = int(time.time())
    claims = {
        "iss": oidc.ISSUER, "aud": "example", "sub": "abcdefghijklmnopqrstuvwxyz",
        "iat": now, "exp": now + 120, "jti": str(uuid4()),
        "events": {"http://schemas.openid.net/event/backchannel-logout": {}},
        **(changes or {}),
    }
    for field in omit:
        claims.pop(field)
    return jwt.encode(claims, signer, algorithm="RS256",
                      headers={"kid": "sample", "typ": "logout+jwt", **(headers or {})})


@pytest.mark.parametrize("change", [
    {"iss": "https://other.invalid"}, {"aud": "other"}, {"aud": ["example", "other"]}, {"azp": "another"},
    {"nonce": "not-for-logout"}, {"nonce": None}, {"sid": "session"}, {"sub": None}, {"sub": ""},
    {"events": []}, {"events": {}}, {"events": {"http://example.invalid": {}}}, {"jti": ""}, {"jti": []},
    {"iat": 1}, {"iat": True}, {"iat": int(time.time()) + 600}, {"exp": 1}, {"exp": "later"},
    {"exp": int(time.time()) + 3600},
])
def test_logout_requires_a_signed_dedicated_subject_event(signer, change):
    signed = _signout(signer, changes=change)
    with pytest.raises(DealError, match="invalid_logout"):
        oidc.verify_logout(signed, {"keys": [_jwk(signer)]}, "example")


@pytest.mark.parametrize("field", ["iss", "aud", "iat", "exp", "sub", "jti", "events"])
def test_logout_rejects_missing_claims(signer, field):
    with pytest.raises(DealError, match="invalid_logout"):
        oidc.verify_logout(_signout(signer, omit=[field]), {"keys": [_jwk(signer)]}, "example")


def test_logout_distinguishes_id_tokens_and_never_follows_a_key_in_the_message(signer):
    record = _jwk(signer)
    now = int(time.time())
    event_id = secrets.token_hex(14)
    signed = _signout(signer, changes={"jti": event_id, "iat": now, "exp": now + 120})
    result = oidc.verify_logout(signed, {"keys": [record]}, "example")
    assert result.buyer == fingerprint("abcdefghijklmnopqrstuvwxyz")
    assert result.receipt == fingerprint(event_id) and result.issued_at == now
    assert event_id not in repr(result)
    with pytest.raises(DealError, match="invalid_identity"):
        oidc._subject(signed, {"keys": [record]}, "example", "nonce")
    wrong = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for invalid in (_identity(signer, "nonce"), _signout(wrong), _signout(signer, headers={"typ": "JWT"}),
                    _signout(signer, headers={"jku": "https://example.invalid"})):
        with pytest.raises(DealError, match="invalid_logout"):
            oidc.verify_logout(invalid, {"keys": [record]}, "example")
    for records in ([], [record, record], [{**record, "use": "enc"}], [{**record, "key_ops": "verify"}]):
        with pytest.raises(DealError, match="invalid_logout"):
            oidc.verify_logout(signed, {"keys": records}, "example")


@pytest.mark.asyncio
async def test_signout_uses_an_expiring_key_cache_and_coalesces_parallel_reads(signer, monkeypatch):
    import asyncio

    clock = [1_000.0]
    calls = []

    async def fetch():
        calls.append(clock[0])
        await asyncio.sleep(0)
        return {"keys": [_jwk(signer)]}

    cache = oidc.LogoutKeys()
    monkeypatch.setattr(oidc, "_download_logout_keys", fetch)
    monkeypatch.setattr(oidc, "monotonic", lambda: clock[0])
    answers = await asyncio.gather(*(cache.read("sample") for _ in range(6)))
    assert len(calls) == 1 and all(row == answers[0] for row in answers)
    for i in range(8):
        await cache.read("unknown" + str(i))
    assert len(calls) == 1
    clock[0] += 61
    assert await cache.read("sample") == answers[0] and len(calls) == 2
