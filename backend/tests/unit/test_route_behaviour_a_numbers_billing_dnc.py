"""HTTP behaviour: revoke a phone number, open the billing portal, DNC check."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.dependencies import (
    CurrentUser,
    get_audit_logger,
    get_current_user,
    get_db_client,
    get_db_pool,
)
from app.api.v1.endpoints.billing import router as billing_router
from app.api.v1.endpoints.dnc import router as dnc_router
from app.api.v1.endpoints.tenant_phone_numbers import router as numbers_router

from tests.unit.test_route_behaviour_a_support import FakePool

TENANT = "11111111-1111-1111-1111-111111111111"
OTHER_TENANT = "99999999-9999-9999-9999-999999999999"
USER = "22222222-2222-2222-2222-222222222222"
DID = "44444444-4444-4444-4444-444444444444"


def _person(role="tenant_admin", tenant_id=TENANT):
    return CurrentUser(id=USER, email="person@example.com", tenant_id=tenant_id, role=role)


def _client(router, *, user=None, overrides=None):
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides.update(overrides or {})
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app, raise_server_exceptions=False)


# -- DELETE /tenant-phone-numbers/{did_id} ------------------------------------

def _numbers(*, owner=TENANT, assigned=False):
    row = {"id": DID, "tenant_id": owner, "status": "verified", "e164": "+12025550123"}

    def handler(kind, sql, args):
        if "SELECT * FROM tenant_phone_numbers" in sql:
            return dict(row) if args == (row["tenant_id"], row["id"]) else None
        if "FROM inbound_did_assignments" in sql:
            return assigned
        if "UPDATE tenant_phone_numbers SET status = 'revoked'" in sql:
            if args != (row["tenant_id"], row["id"]):
                return None
            row["status"] = "revoked"
            return dict(row)
        return None

    return row, FakePool(handler)


def _revoke(pool, user):
    client = _client(numbers_router, user=user, overrides={get_db_pool: lambda: pool})
    return client.delete(f"/api/v1/tenant-phone-numbers/{DID}")


def test_admin_revokes_a_number_and_it_is_audited():
    row, pool = _numbers()
    response = _revoke(pool, _person())

    assert response.status_code == 204
    assert response.content == b""
    assert row["status"] == "revoked"
    assert pool.matching("UPDATE tenant_phone_numbers")[0][2] == (TENANT, DID)
    audit = pool.matching("INSERT INTO inbound_audit_events")[0][2]
    assert audit[:4] == (TENANT, USER, "tenant_admin", DID)
    assert "+12025550123" not in " ".join(map(str, audit))


@pytest.mark.parametrize(
    "user, status",
    [(None, 401), (_person(role="user"), 403), (_person(tenant_id=None), 403)],
)
def test_revoking_is_refused_without_an_admin_of_a_workspace(user, status):
    row, pool = _numbers()

    assert _revoke(pool, user).status_code == status
    assert row["status"] == "verified"
    assert pool.statements == []


def test_another_workspaces_number_is_not_found():
    row, pool = _numbers(owner=OTHER_TENANT)
    response = _revoke(pool, _person())

    assert response.status_code == 404
    assert row["status"] == "verified"
    assert pool.matching("UPDATE tenant_phone_numbers") == []


def test_a_number_still_assigned_to_inbound_cannot_be_revoked():
    row, pool = _numbers(assigned=True)
    response = _revoke(pool, _person())

    assert response.status_code == 409
    assert row["status"] == "verified"
    assert pool.matching("UPDATE tenant_phone_numbers") == []


# -- POST /billing/portal -----------------------------------------------------

class _TenantTable:
    """The one table read the portal makes: the workspace's customer id."""

    def __init__(self, customers):
        self.customers, self.asked = customers, []

    def table(self, name):
        assert name == "tenants"
        return self

    def select(self, *_):
        return self

    def eq(self, column, value):
        assert column == "id"
        self.asked.append(value)
        return self

    def single(self):
        return self

    def execute(self):
        customer = self.customers.get(self.asked[-1])
        return SimpleNamespace(data={"stripe_customer_id": customer} if customer else None)


@pytest.fixture
def stripe_edge(monkeypatch):
    """Replace only the call that leaves the process."""
    from app.domain.services import billing_checkout, billing_mode, billing_service

    monkeypatch.setattr(billing_mode, "get_billing_mode", lambda **_: "test")
    if billing_service.STRIPE_AVAILABLE:
        monkeypatch.setattr(billing_service.stripe, "api_key", None)
    monkeypatch.setattr(
        billing_checkout,
        "get_settings",
        lambda: SimpleNamespace(
            frontend_url="https://app.example.com",
            allowed_origins=["https://app.example.com"],
        ),
    )
    monkeypatch.setenv("STRIPE_PORTAL_CONFIGURATION_ID", "bpc_example")
    edge = SimpleNamespace(calls=[], customer_tenant=TENANT, fail=False)

    async def call(self, resource, method, *args, **kwargs):
        edge.calls.append((resource, method, args, kwargs))
        if resource == "Customer":
            return {"id": args[0], "livemode": False, "metadata": {"tenant_id": edge.customer_tenant}}
        if edge.fail:
            raise ConnectionError("provider unreachable")
        return SimpleNamespace(url="https://billing.example.com/session")

    monkeypatch.setattr(billing_service.BillingService, "_stripe_call", call)
    return edge


def _portal(*, user, table=None, body=None):
    table = table or _TenantTable({TENANT: "cus_example"})
    audit = AsyncMock()
    client = _client(
        billing_router,
        user=user,
        overrides={get_db_client: lambda: table, get_audit_logger: lambda: audit},
    )
    return client.post("/api/v1/billing/portal", json=body or {}), table, audit


def test_owner_gets_a_portal_link_for_their_own_customer(stripe_edge):
    response, table, audit = _portal(user=_person())

    assert response.status_code == 200
    assert response.json() == {
        "portal_url": "https://billing.example.com/session",
        "mock_mode": False,
        "message": None,
    }
    assert table.asked == [TENANT]
    assert stripe_edge.calls[-1] == (
        "billing_portal.Session",
        "create",
        (),
        {
            "customer": "cus_example",
            "return_url": "https://app.example.com/billing",
            "configuration": "bpc_example",
        },
    )
    assert audit.log.await_args.kwargs["action"] == "portal_session_created"
    assert audit.log.await_args.kwargs["tenant_id"] == TENANT


@pytest.mark.parametrize(
    "user, status",
    [(None, 401), (_person(role="user"), 403), (_person(role="billing_user"), 403)],
)
def test_the_portal_is_refused_without_billing_admin(stripe_edge, user, status):
    response, table, audit = _portal(user=user)

    assert response.status_code == status
    assert table.asked == [] and stripe_edge.calls == []
    audit.log.assert_not_awaited()


def test_a_customer_belonging_to_another_workspace_opens_no_session(stripe_edge):
    stripe_edge.customer_tenant = OTHER_TENANT
    response, _, audit = _portal(user=_person())

    assert response.status_code == 400
    assert [call[0] for call in stripe_edge.calls] == ["Customer"]
    audit.log.assert_not_awaited()


def test_a_workspace_without_a_customer_is_told_so(stripe_edge):
    response, _, _ = _portal(user=_person(), table=_TenantTable({}))

    assert response.status_code == 400
    assert stripe_edge.calls == []


def test_a_provider_failure_is_reported_without_its_detail(stripe_edge):
    stripe_edge.fail = True
    response, _, audit = _portal(user=_person())

    assert response.status_code == 500
    assert response.json() == {
        "detail": "The billing portal could not be opened. Please try again."
    }
    audit.log.assert_not_awaited()


def test_the_caller_cannot_choose_the_return_address(stripe_edge):
    response, _, _ = _portal(user=_person(), body={"return_url": "https://evil.example.net"})

    assert response.status_code == 422
    assert stripe_edge.calls == []


# -- GET /dnc/check -----------------------------------------------------------

def _dnc(entries, *, grants=None):
    def handler(kind, sql, args):
        if "FROM user_permissions" in sql:
            return [{"name": name} for name in grants or []]
        if "FROM dnc_entries" in sql:
            tenant_id, number = args
            for owner, listed in entries:
                if listed == number and owner in (tenant_id, None):
                    return {"found": 1}
        return None

    return FakePool(handler)


def _check(pool, *, user, number="+1 (202) 555-0123"):
    client = _client(dnc_router, user=user, overrides={get_db_pool: lambda: pool})
    return client.get("/api/v1/dnc/check", params={"e164": number})


@pytest.mark.parametrize(
    "entries, listed",
    [
        ([(TENANT, "+12025550123")], True),
        ([(None, "+12025550123")], True),
        ([(OTHER_TENANT, "+12025550123")], False),
        ([], False),
    ],
)
def test_check_sees_own_and_global_entries_only(entries, listed):
    pool = _dnc(entries)
    response = _check(pool, user=_person(role="user"))

    assert response.status_code == 200
    assert response.json() == {"e164": "+1 (202) 555-0123", "on_dnc": listed}
    assert pool.matching("FROM dnc_entries")[0][2] == (TENANT, "+12025550123")


@pytest.mark.parametrize(
    "user, status",
    [(None, 401), (_person(role="billing_user"), 403), (_person(tenant_id=None), 403)],
)
def test_check_is_refused_without_call_access(user, status):
    pool = _dnc([(TENANT, "+12025550123")])

    assert _check(pool, user=user).status_code == status
    assert pool.matching("FROM dnc_entries") == []


@pytest.mark.parametrize("grant, status", [("calls:read", 200), ("billing:read", 403)])
def test_check_follows_the_grants_in_the_database(monkeypatch, grant, status):
    pool = _dnc([], grants=[grant])
    monkeypatch.setattr("app.core.container.get_db_pool_from_container", lambda: pool)

    assert _check(pool, user=_person(role="user")).status_code == status


def test_a_database_failure_never_reads_as_safe_to_call():
    def handler(kind, sql, args):
        if "FROM dnc_entries" in sql:
            raise OSError("database unavailable")

    response = _check(FakePool(handler), user=_person())

    assert response.status_code == 500
    assert "on_dnc" not in response.text
