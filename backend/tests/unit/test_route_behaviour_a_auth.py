"""HTTP behaviour: passkey check, passkey rename and email verification."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.api.v1.dependencies import (
    CurrentUser,
    get_audit_logger,
    get_current_user,
    get_db_client,
)
from app.api.v1.endpoints.auth import router as auth_router
from app.api.v1.endpoints.auth._shared import limiter
from app.api.v1.endpoints.passkeys import router as passkeys_router
from app.core.security.verification_tokens import hash_verification_token

from tests.unit.test_route_behaviour_a_support import FakePool

TENANT = "11111111-1111-1111-1111-111111111111"
USER = "22222222-2222-2222-2222-222222222222"
OTHER_USER = "33333333-3333-3333-3333-333333333333"
PASSKEY = "44444444-4444-4444-4444-444444444444"


@pytest.fixture(autouse=True)
def _fresh_rate_limit():
    limiter.reset()
    yield
    limiter.reset()


def _client(pool, *, user=None, audit=None):
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(passkeys_router, prefix="/api/v1")
    app.dependency_overrides[get_db_client] = lambda: SimpleNamespace(pool=pool)
    app.dependency_overrides[get_audit_logger] = lambda: audit or AsyncMock()
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app, raise_server_exceptions=False)


# -- POST /auth/passkey-check -------------------------------------------------

def _accounts(accounts):
    def handler(kind, sql, args):
        if "SELECT passkey_count FROM user_profiles" in sql:
            account = accounts.get(args[0])
            # The query itself must exclude inactive accounts.
            if account is None or ("is_active = TRUE" in sql and not account["is_active"]):
                return None
            return account
        return None

    return handler


@pytest.mark.parametrize(
    "email, expected",
    [
        ("Has.Key@Example.com", True),
        ("nokey@example.com", False),
        ("disabled@example.com", False),
        ("nobody@example.com", False),
    ],
)
def test_passkey_check_answers_only_yes_or_no(email, expected):
    pool = FakePool(_accounts({
        "has.key@example.com": {"passkey_count": 2, "is_active": True},
        "nokey@example.com": {"passkey_count": 0, "is_active": True},
        "disabled@example.com": {"passkey_count": 1, "is_active": False},
    }))
    # The email on its own is exactly what both web clients send.
    response = _client(pool).post("/api/v1/auth/passkey-check", json={"email": email})

    assert response.status_code == 200
    assert response.json() == {"has_passkeys": expected}
    assert pool.matching("SELECT passkey_count")[0][2] == (email.lower(),)


def test_passkey_check_stops_one_visitor_after_ten_tries_a_minute():
    client = _client(FakePool(_accounts({})))
    body = {"email": "nobody@example.com"}
    codes = [client.post("/api/v1/auth/passkey-check", json=body).status_code for _ in range(11)]

    assert codes == [200] * 10 + [429]


# -- PATCH /auth/passkeys/{passkey_id} ----------------------------------------

def _passkey_store():
    store = {uuid.UUID(PASSKEY): {"owner": uuid.UUID(USER), "name": "Old name"}}

    def handler(kind, sql, args):
        if "UPDATE user_passkeys SET display_name" in sql:
            name, key_id, user_id = args
            row = store.get(key_id)
            if row is None or ("user_id = $3" in sql and row["owner"] != user_id):
                return "UPDATE 0"
            row["name"] = name
            return "UPDATE 1"
        return None

    return store, FakePool(handler)


def _person(user_id=USER):
    return CurrentUser(id=user_id, email="person@example.com", tenant_id=TENANT, role="user")


def test_owner_renames_their_passkey_inside_their_workspace():
    store, pool = _passkey_store()
    response = _client(pool, user=_person()).patch(
        f"/api/v1/auth/passkeys/{PASSKEY}", json={"display_name": "Work laptop"}
    )

    assert response.status_code == 200
    assert response.json() == {
        "passkey_id": PASSKEY,
        "display_name": "Work laptop",
        "message": "Passkey renamed successfully.",
    }
    assert store[uuid.UUID(PASSKEY)]["name"] == "Work laptop"
    assert pool.matching(f"SET LOCAL app.current_tenant_id = '{TENANT}'")


def test_renaming_a_passkey_needs_a_sign_in():
    store, pool = _passkey_store()
    response = _client(pool).patch(
        f"/api/v1/auth/passkeys/{PASSKEY}", json={"display_name": "Mine now"}
    )

    assert response.status_code == 401
    assert store[uuid.UUID(PASSKEY)]["name"] == "Old name"
    assert pool.statements == []


def test_another_person_cannot_rename_the_passkey():
    store, pool = _passkey_store()
    response = _client(pool, user=_person(OTHER_USER)).patch(
        f"/api/v1/auth/passkeys/{PASSKEY}", json={"display_name": "Mine now"}
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Passkey not found."}
    assert store[uuid.UUID(PASSKEY)]["name"] == "Old name"


def test_a_malformed_passkey_id_is_not_a_server_error():
    _, pool = _passkey_store()
    response = _client(pool, user=_person()).patch(
        "/api/v1/auth/passkeys/not-a-uuid", json={"display_name": "Name"}
    )

    assert response.status_code == 422


# -- GET /auth/verify-email ---------------------------------------------------

TOKEN = "example-verification-token"


def _verification_store(*, expires_in=timedelta(hours=1), verified=False):
    row = {
        "id": uuid.UUID(USER),
        "email": "person@example.com",
        "verification_token": hash_verification_token(TOKEN),
        "verification_token_expires_at": datetime.now(timezone.utc) + expires_in,
        "is_verified": verified,
    }

    def handler(kind, sql, args):
        if "FROM user_profiles WHERE verification_token = $1" in sql:
            return dict(row) if row["verification_token"] == args[0] else None
        if "UPDATE user_profiles SET is_verified = TRUE" in sql:
            assert args == (row["id"],)
            row["is_verified"] = True
            if "verification_token = NULL" in sql:
                row["verification_token"] = None
        return None

    return row, FakePool(handler)


def test_a_valid_link_verifies_the_account_once():
    row, pool = _verification_store()
    audit = AsyncMock()
    client = _client(pool, audit=audit)

    first = client.get("/api/v1/auth/verify-email", params={"token": TOKEN})

    assert first.status_code == 200
    assert first.json()["email"] == "person@example.com"
    assert first.json()["message"].startswith("Email verified successfully")
    assert row["is_verified"] is True
    assert audit.log.await_args.kwargs["action"] == "email_verified"
    assert audit.log.await_args.kwargs["actor_id"] == row["id"]

    again = client.get("/api/v1/auth/verify-email", params={"token": TOKEN})
    assert again.status_code == 404
    assert len(pool.matching("UPDATE user_profiles")) == 1
    assert audit.log.await_count == 1


def test_the_stored_value_is_never_the_raw_link_token():
    _, pool = _verification_store()
    _client(pool).get("/api/v1/auth/verify-email", params={"token": TOKEN})

    assert pool.matching("WHERE verification_token = $1")[0][2] == (
        hash_verification_token(TOKEN),
    )


@pytest.mark.parametrize(
    "store_kwargs, token, status",
    [
        ({}, "someone-elses-guess", 404),
        ({"expires_in": timedelta(seconds=-1)}, TOKEN, 410),
        ({}, "", 400),
    ],
)
def test_a_wrong_expired_or_empty_link_changes_nothing(store_kwargs, token, status):
    row, pool = _verification_store(**store_kwargs)
    audit = AsyncMock()

    response = _client(pool, audit=audit).get(
        "/api/v1/auth/verify-email", params={"token": token}
    )

    assert response.status_code == status
    assert row["is_verified"] is False
    assert pool.matching("UPDATE user_profiles") == []
    audit.log.assert_not_awaited()


def test_an_already_verified_account_is_not_written_again():
    _, pool = _verification_store(verified=True)
    response = _client(pool).get("/api/v1/auth/verify-email", params={"token": TOKEN})

    assert response.status_code == 200
    assert response.json()["message"] == "Email is already verified."
    assert pool.matching("UPDATE user_profiles") == []
