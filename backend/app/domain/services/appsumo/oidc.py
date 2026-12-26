"""Short-lived proof of AppSumo ownership. A proof alone never creates a Talklee session.

https://docs.licensing.appsumo.com/sign-in/sign-in__redeem.html
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass, field
from time import monotonic
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from app.core.config import Settings

from .licenses import DealError, fingerprint
from .webhook import json_object, key_digest

ISSUER = "https://appsumo.com/oauth2"
CALLBACK = "/api/v1/auth/appsumo/callback"
DESTINATION = "/appsumo"
SESSION = "__Host-talklee-as-session"
CLAIM = "__Host-talklee-as-claim"
_MAX_BYTES = 128 * 1024


def _origin(url: str) -> str:
    try:
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.hostname and parts.port in {None, 443}
                and parts.path in {"", "/"} and not parts.query and not parts.fragment
                and parts.username is None and parts.password is None
                and re.fullmatch(r"[A-Za-z0-9.-]+(?::443)?", parts.netloc)):
            return "https://" + parts.netloc
    except ValueError:
        pass
    raise DealError("configuration")


@dataclass(frozen=True, slots=True)
class Client:
    client_id: str
    client_proof: str = field(repr=False)
    product_id: int
    redirect_uri: str
    destination: str

    @classmethod
    def configured(cls, settings: Settings) -> Client:
        origin = _origin(settings.frontend_url)
        callback = _origin(settings.api_base_url) + CALLBACK
        if (origin not in settings.allowed_origins or not settings.appsumo_product_id
                or not (settings.appsumo_client_id or "").strip() or not settings.appsumo_client_secret
                or not settings.appsumo_client_secret.get_secret_value().strip()):
            raise DealError("configuration")
        return cls(settings.appsumo_client_id, settings.appsumo_client_secret.get_secret_value(),
                   settings.appsumo_product_id, callback, origin + DESTINATION)


@dataclass(frozen=True, slots=True, repr=False)
class Authorization:
    url: str
    cookie: str


@dataclass(frozen=True, slots=True, repr=False)
class Proof:
    reference: bytes
    subject: str
    tier: int
    issued_at: int


def _pkce(verifier: str) -> str:
    raw = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def validate_start(issuer: str, ticket: str) -> None:
    if issuer != ISSUER or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", ticket):
        raise DealError("invalid_start")


async def begin(conn, client: Client, issuer: str, ticket: str) -> Authorization:
    validate_start(issuer, ticket)
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    cookie = verifier + "." + nonce
    await conn.execute("SELECT public.appsumo_begin_signin($1,$2)", fingerprint(state), fingerprint(cookie))
    query = urlencode({
        "client_id": client.client_id,
        "response_type": "code",
        "redirect_uri": client.redirect_uri,
        "scope": "openid email profile appsumo:licenses",
        "state": state,
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": _pkce(verifier),
        "appsumo_redemption": ticket,
    })
    return Authorization(ISSUER + "/authorize?" + query, cookie)


async def consume(conn, issuer: str, state: str, browser: str) -> tuple[str, str]:
    """Commit consumption before the token request, including for denied or failed requests."""
    if (issuer != ISSUER or not re.fullmatch(r"[A-Za-z0-9_-]{43}", state)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}\.[A-Za-z0-9_-]{43}", browser)):
        raise DealError("invalid_state")
    valid = await conn.fetchval("SELECT public.appsumo_take_signin($1,$2)", fingerprint(state), fingerprint(browser))
    if not valid:
        raise DealError("invalid_state")
    verifier, nonce = browser.split(".")
    return verifier, nonce


async def _json(http: httpx.AsyncClient, method: str, suffix: str, **kwargs):
    async with http.stream(method, ISSUER + suffix, follow_redirects=False,
                           headers={"Accept": "application/json", "Accept-Encoding": "identity"}, **kwargs) as response:
        if response.status_code != 200:
            raise DealError("partner_unavailable")
        raw = bytearray()
        async for block in response.aiter_bytes():
            if len(raw) + len(block) > _MAX_BYTES:
                raise DealError("invalid_response")
            raw.extend(block)
        return json_object(bytes(raw))


def _header(value: str) -> dict:
    """Choose a named issuer key without following any embedded key or URL."""
    header = jwt.get_unverified_header(value)
    kid = header.get("kid")
    if (header.get("alg") != "RS256" or not isinstance(kid, str) or not 0 < len(kid) <= 256
            or any(name in header for name in ("jku", "jwk", "x5u", "crit", "b64"))):
        raise ValueError("header")
    return header


def _verified(value: str, keys: dict, client_id: str, *, signout: bool) -> dict:
    header = _header(value)
    if signout:
        if header.get("typ") != "logout+jwt":
            raise ValueError("logout type")
    elif header.get("typ", "JWT") not in {"JWT", "jwt"}:
        raise ValueError("identity type")
    candidates = [k for k in keys["keys"] if isinstance(k, dict) and k.get("kid") == header["kid"]]
    if len(candidates) != 1:
        raise ValueError("signer")
    selected = candidates[0]
    if (selected.get("kty") != "RSA" or selected.get("alg", "RS256") != "RS256" or selected.get("use", "sig") != "sig"
            or ("key_ops" in selected and (not isinstance(selected["key_ops"], list)
                                           or "verify" not in selected["key_ops"]))):
        raise ValueError("key usage")
    public_key = jwt.PyJWK.from_dict(selected, algorithm="RS256").key
    needed = ["exp", "iat", "sub", "aud", "iss"] + (["jti", "events"] if signout else ["nonce"])
    claims = jwt.decode(
        value, public_key, algorithms=["RS256"], audience=client_id, issuer=ISSUER,
        options={"require": needed, "strict_aud": True},
    )
    if (type(claims["iat"]) is not int or type(claims["exp"]) is not int
            or not 0 < claims["exp"] - claims["iat"] <= (120 if signout else 300)
            or claims["iat"] < time.time() - 300 or claims.get("azp", client_id) != client_id
            or not isinstance(claims["sub"], str) or not re.fullmatch(r"[a-z0-9_-]{1,255}", claims["sub"])):
        raise ValueError("claims")
    return claims


_INVALID_PROOF = (jwt.PyJWTError, KeyError, ValueError, TypeError, OverflowError, AttributeError, RecursionError)


def _subject(identity: str, keys: dict, client_id: str, nonce: str) -> tuple[str, int]:
    try:
        claims = _verified(identity, keys, client_id, signout=False)
        if (not isinstance(claims["nonce"], str) or not hmac.compare_digest(claims["nonce"], nonce)
                or "events" in claims):
            raise DealError("invalid_identity")
        return claims["sub"], claims["iat"]
    except _INVALID_PROOF:
        raise DealError("invalid_identity") from None


@dataclass(frozen=True, slots=True, repr=False)
class Signout:
    buyer: bytes
    receipt: bytes
    issued_at: int


def logout_kid(value: str) -> str:
    """Reject a malformed envelope before a key lookup or a failure counter."""
    try:
        if (len(value) <= 16_384 and re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+){2}", value)):
            header = _header(value)
            if header.get("typ") == "logout+jwt":
                return header["kid"]
    except _INVALID_PROOF:
        pass
    raise DealError("invalid_logout")


def verify_logout(value: str, keys: dict, client_id: str) -> Signout:
    """Verify an AppSumo back-channel message and retain only opaque identifiers."""
    try:
        claims = _verified(value, keys, client_id, signout=True)
        if ("nonce" in claims or "sid" in claims or not isinstance(claims["jti"], str)
                or not 0 < len(claims["jti"].strip()) <= 512 or not isinstance(claims["events"], dict)
                or "http://schemas.openid.net/event/backchannel-logout" not in claims["events"]):
            raise ValueError("unexpected logout")
        return Signout(fingerprint(claims["sub"]), fingerprint(claims["jti"]), claims["iat"])
    except _INVALID_PROOF:
        raise DealError("invalid_logout") from None


async def _download_logout_keys() -> dict:
    try:
        async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False) as http:
            result = await _json(http, "GET", "/jwks")
        if isinstance(result.get("keys"), list) and 1 <= len(result["keys"]) <= 64:
            return result
    except (httpx.HTTPError, TimeoutError, DealError):
        pass
    raise DealError("partner_unavailable")


class LogoutKeys:
    """Coalesce issuer reads. Unknown signing IDs cannot trigger an unbounded refresh loop."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.current = None
        self.expires = self.refresh = 0.0

    async def read(self, kid: str) -> dict:
        async with self.lock:
            now = monotonic()
            if self.current and now < self.expires:
                if now < self.refresh or any(isinstance(k, dict) and k.get("kid") == kid for k in self.current["keys"]):
                    return self.current
            if now < self.refresh:
                raise DealError("partner_unavailable")
            self.refresh = now + 5
            self.current = await _download_logout_keys()
            self.expires = monotonic() + 60
            return self.current


logout_keys = LogoutKeys()


async def exchange(client: Client, code: str, verifier: str, nonce: str, *, transport=None) -> Proof:
    if not re.fullmatch(r"[\x21-\x7e]{1,2048}", code):
        raise DealError("invalid_code")
    try:
        async with asyncio.timeout(10), httpx.AsyncClient(
                timeout=5, trust_env=False, follow_redirects=False, transport=transport) as http:
            data = await _json(http, "POST", "/token", auth=(client.client_id, client.client_proof), data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": client.redirect_uri,
                "code_verifier": verifier,
            })
            if (not isinstance(data.get("id_token"), str) or not isinstance(data.get("scope"), str)
                    or not {"openid", "appsumo:licenses"}.issubset(data["scope"].split())):
                raise DealError("invalid_response")
            keys = await _json(http, "GET", "/jwks")
            subject, issued_at = _subject(data["id_token"], keys, client.client_id, nonce)
            proof = data.get("appsumo_redemption")
            if not isinstance(proof, dict):
                raise DealError("missing_license")
            if (type(proof.get("product_id")) is not int or proof["product_id"] != client.product_id
                    or proof.get("status") != "active" or type(proof.get("tier")) is not int or proof["tier"] < 1):
                raise DealError("invalid_license")
            return Proof(key_digest(proof.get("license_key")), subject, proof["tier"], issued_at)
    except (httpx.HTTPError, TimeoutError):
        raise DealError("partner_unavailable") from None
