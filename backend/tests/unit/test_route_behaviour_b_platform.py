"""HTTP behaviour: platform secrets, supplier statements and the API documentation pages."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.v1.dependencies import get_audit_logger, get_db_client, get_secrets_manager
from app.api.v1.endpoints import secrets
from app.api.v1.endpoints.admin import usage
from app.domain.services.secrets_manager import SecretsManager, SecretType
from tests.unit.test_route_behaviour_b_fakes import (
    FakePool, account, admin_rules, build_app, call,
)

SECRETS = "/api/v1/admin/secrets/platform/secrets"
STATEMENTS = "/api/v1/admin/usage/statements"


def _admin():
    return account(role="platform_admin", tenant_id=None)


# ---- 31. POST /admin/secrets/platform/secrets ------------------------------

class Audit:
    def __init__(self):
        self.entries: list[dict] = []

    async def log(self, **kwargs):
        self.entries.append(kwargs)


async def _create_secret(user, pool, audit, body):
    manager = SecretsManager(pool, master_key=os.urandom(32))
    app = build_app(secrets.router, user=user, overrides={
        get_secrets_manager: lambda: manager, get_audit_logger: lambda: audit,
    })
    return await call(app, "POST", SECRETS, json=body)


def _secret_body(value):
    return {"secret_name": "synthetic-provider", "secret_type": SecretType.PLATFORM.value, "value": {"key": value}}


async def test_a_platform_secret_is_stored_encrypted_and_audited():
    user, pool, audit, plain = _admin(), FakePool(), Audit(), uuid4().hex
    response = await _create_secret(user, pool, audit, _secret_body(plain))
    assert response.status_code == 200, response.text
    assert response.json()["created"] is True and plain not in response.text
    [(_sql, args)] = pool.conn.statements("INSERT INTO tenant_secrets")
    secret_id, tenant_id, created_by, secret_type, name = args[:5]
    assert str(secret_id) == response.json()["secret_id"]
    assert (tenant_id, str(created_by), secret_type, name) == (None, user.id, SecretType.PLATFORM.value, "synthetic-provider")
    assert plain.encode() not in args[6]
    assert plain not in repr(pool.conn.log) and plain not in repr(audit.entries)
    [entry] = audit.entries
    assert entry["action"] == "platform_secret_created" and str(entry["resource_id"]) == str(secret_id)


def _tenant_admin():
    user = account(role="tenant_admin")
    user.set_permissions({"campaigns:read"})
    return user


@pytest.mark.parametrize("user,expected", [(None, 401), (_tenant_admin(), 403)])
async def test_platform_secrets_refuse_workspace_accounts(user, expected):
    pool, audit = FakePool(), Audit()
    response = await _create_secret(user, pool, audit, _secret_body(uuid4().hex))
    assert response.status_code == expected, response.text
    assert pool.conn.log == [] and audit.entries == []


async def test_a_failed_secret_write_is_not_reported_as_created():
    pool, audit = FakePool(("INSERT INTO tenant_secrets", ConnectionError("synthetic"))), Audit()
    response = await _create_secret(_admin(), pool, audit, _secret_body(uuid4().hex))
    assert response.status_code == 500
    assert audit.entries == []


# ---- 34. GET /admin/usage/statements ---------------------------------------

@pytest.fixture
def live_session(monkeypatch):
    state = SimpleNamespace(active=True)

    async def get_session(_conn, session_id, *, user_id):
        return {"id": session_id, "user_id": user_id, "mfa_verified": True} if state.active else None

    monkeypatch.setattr("app.core.security.sessions.get_session_by_id", get_session)
    return state


def _statement(n):
    return {"id": uuid4(), "request_id": uuid4(), "supplier": "deepgram", "source_kind": "usage_export",
            "account_id": uuid4(), "reference": f"capture {n}", "period_start": date(2026, 1, 1),
            "period_end": date(2026, 1, 31), "currency": "USD", "reported_charges": Decimal("0.25"),
            "source_sha256": "0" * 64, "evidence_sha256": "1" * 64,
            "normalized": json.dumps({"entries": [{}, {}]}), "imported_by": uuid4(),
            "imported_at": datetime(2026, 2, 1, tzinfo=timezone.utc), "supersedes_id": None}


async def _list(user, pool, **params):
    app = build_app(usage.router, user=user, prefix="/api/v1/admin",
                    overrides={get_db_client: lambda: SimpleNamespace(pool=pool)})
    return await call(app, "GET", STATEMENTS,
                      params={"from_date": "2026-01-01", "to_date": "2026-01-31", **params})


async def test_statements_are_listed_for_the_period_one_page_at_a_time(live_session):
    user = _admin()
    pool = FakePool(*admin_rules(user.id),
                    ("FROM supplier_statement_evidence WHERE period_start", [_statement(1), _statement(2)]))
    response = await _list(user, pool, limit=1, offset=3)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["has_more"], body["limit"], body["offset"], body["net_spend"]) == (True, 1, 3, None)
    [item] = body["items"]
    assert item["reference"] == "capture 1" and item["stage"] == "imported"
    assert item["normalized"]["entry_count"] == 2 and "entries" not in item["normalized"]
    [(_sql, args)] = pool.conn.statements("FROM supplier_statement_evidence WHERE period_start")
    assert args == (date(2026, 1, 1), date(2026, 1, 31), 2, 3)


@pytest.mark.parametrize("user,expected", [(None, 401), (account(role="tenant_admin"), 403)])
async def test_statements_refuse_anyone_but_a_platform_admin(live_session, user, expected):
    pool = FakePool()
    response = await _list(user, pool)
    assert response.status_code == expected, response.text
    assert pool.conn.log == []


async def test_statements_refuse_an_ended_session(live_session):
    live_session.active = False
    user = _admin()
    pool = FakePool(*admin_rules(user.id))
    response = await _list(user, pool)
    assert response.status_code == 401, response.text
    assert not pool.conn.statements("supplier_statement_evidence")


async def test_statements_failure_is_503_and_never_an_empty_total(live_session):
    user = _admin()
    pool = FakePool(*admin_rules(user.id), ("FROM supplier_statement_evidence", ConnectionError("synthetic")))
    response = await _list(user, pool)
    assert response.status_code == 503, response.text
    assert "items" not in response.json()


async def test_statements_refuse_a_reversed_period(live_session):
    pool = FakePool()
    response = await _list(_admin(), pool, to_date="2025-12-01")
    assert response.status_code == 400 and pool.conn.log == []


# ---- API documentation pages ------------------------------------------------

_DOC_PATHS = ("/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc")

# A fresh interpreter, because app.main decides at import time. No lifespan is
# run, so nothing connects anywhere.
_PROBE = """
import json
from fastapi.testclient import TestClient
from app.main import app
client = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)
print("RESULT " + json.dumps({p: client.get(p).status_code for p in %r}))
""" % (_DOC_PATHS,)


@pytest.mark.parametrize("environment,expected", [
    ("production", 404), ("development", 200),
])
def test_documentation_pages_follow_the_environment(environment, expected):
    env = {**os.environ, "ENVIRONMENT": environment, "PYTHONDONTWRITEBYTECODE": "1"}
    env.setdefault("JWT_SECRET", uuid4().hex + uuid4().hex)
    done = subprocess.run([sys.executable, "-c", _PROBE], cwd=Path(__file__).resolve().parents[2],
                          env=env, capture_output=True, text=True, timeout=180)
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, done.stderr[-3000:]
    assert json.loads(lines[-1][len("RESULT "):]) == {path: expected for path in _DOC_PATHS}
