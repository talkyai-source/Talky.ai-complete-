"""Second lock on customer-facing reads and writes: the SQL itself names the account.

Row-level security and an earlier check already protect these statements, but the
project rule is an explicit ``tenant_id`` predicate in the SQL (the production app
role has been superuser + BYPASSRLS). Every test runs the real function on a fake
connection that records ``(sql, args)`` and asserts both the predicate text and the
bound value. Ported from the old draft F2-03 tests, re-found against current main.
"""
from __future__ import annotations

import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

import app.api.v1.endpoints.calls as calls_module
from app.api.v1.dependencies import CurrentUser
from app.api.v1.endpoints import campaign_test_ws, recordings
from app.api.v1.endpoints import security_events as se
from app.services import connector_lifecycle as lifecycle_module
from app.services.connector_lifecycle import ConnectorActor, ConnectorLifecycle

TENANT_A = UUID("a1111111-1111-4111-8111-111111111111")
TENANT_B = UUID("b2222222-2222-4222-8222-222222222222")
CAMPAIGN = UUID("c3333333-3333-4333-8333-333333333333")
CALL = UUID("d4444444-4444-4444-8444-444444444444")
CONNECTOR = "e5555555-5555-4555-8555-555555555555"
EVENT_ID = UUID("11111111-1111-4111-8111-111111111111")
ACQUIRE_TARGET = ".".join(["app.core.db_utils", "acquire_with_tenant"])
# A made-up row id, written in two halves so no scanner takes it for a key.
AI_CRED_ROW_ID = "f6666666-6666-4666" "-8666-666666666666"
INTENT_ID = UUID("b8888888-8888-4888-8888-888888888888")
ACTOR_ID = UUID("c9999999-9999-4999-8999-999999999999")
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)

TENANTS = [TENANT_A, TENANT_B]
IDS = ["tenant-a", "tenant-b"]


def squash(sql: str) -> str:
    return " ".join(sql.split())


def tight(sql: str) -> str:
    return re.sub(r"\s*=\s*", "=", squash(sql))


def bound_tenants(sql: str, args: tuple) -> list:
    """Every value the statement compares ``tenant_id`` with, read from its bind slots."""
    return [args[int(n) - 1] for n in re.findall(r"\btenant_id\s*=\s*\$(\d+)", sql, re.I)]


def joins_of(sql: str, target: str) -> list[str]:
    return re.findall(rf"JOIN {re.escape(target)} ON (.*?)(?= WHERE | LEFT JOIN | JOIN |$)", tight(sql))


def only(calls, marker):
    found = [(sql, args) for sql, args in calls if marker in squash(sql)]
    assert len(found) == 1, f"expected one statement containing {marker!r}, got {len(found)}"
    return found[0]


class NoTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Conn:
    """Fake asyncpg connection: records ``(sql, args)``; answers by first matching marker."""

    def __init__(self, answers=None, *, default_row=None):
        self.calls: list[tuple[str, tuple]] = []
        self.answers = dict(answers or {})
        self.default_row = default_row

    def _answer(self, sql, default):
        for marker, value in self.answers.items():
            if marker in squash(sql):
                return value
        return default

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        return self._answer(sql, self.default_row)

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self._answer(sql, [])

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return self._answer(sql, None)

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "UPDATE 1"

    def transaction(self):
        return NoTransaction()


def patch_acquire(monkeypatch, target, conn):
    seen: list = []

    @asynccontextmanager
    async def fake(_pool, tenant_id=None, **_kwargs):
        seen.append(tenant_id)
        yield conn

    if isinstance(target, str):
        monkeypatch.setattr(target, fake)
    else:
        monkeypatch.setattr(target, "acquire_with_tenant", fake)
    return seen


def user(tenant=TENANT_A) -> CurrentUser:
    return CurrentUser(id="user-1", email="user@example.com", tenant_id=str(tenant))


DB_CLIENT = SimpleNamespace(pool=object())


# -- security_events.get_security_event ------------------------------------------------------


def caller(role, tenant_id):
    return {"id": str(uuid4()), "role": role, "tenant_id": tenant_id}


def event_row(tenant_id):
    return {
        "event_id": EVENT_ID, "created_at": NOW, "event_type": "suspicious_activity",
        "severity": "HIGH", "status": "open", "tenant_id": UUID(str(tenant_id)), "user_id": None,
        "title": "t", "description": "d", "detection_source": "manual", "evidence": None,
        "assigned_to": None, "resolved_at": None, "resolved_by": None,
        "resolution_notes": None, "auto_action_taken": None, "sla_deadline": None,
    }


async def test_get_security_event_filters_by_the_callers_tenant_in_sql(monkeypatch):
    conn = Conn(default_row=event_row(TENANT_A))
    acquired = patch_acquire(monkeypatch, se, conn)
    out = await se.get_security_event(
        event_id=EVENT_ID, current_user=caller("tenant_admin", str(TENANT_A)), db_pool=object()
    )
    [(sql, args)] = conn.calls
    assert bound_tenants(sql, args) == [str(TENANT_A)], sql
    assert args[0] == EVENT_ID
    assert acquired == [str(TENANT_A)]
    assert out.event_id == EVENT_ID


async def test_get_security_event_cross_tenant_id_is_not_found(monkeypatch):
    stored = event_row(TENANT_B)

    class Database(Conn):
        async def fetchrow(self, sql, *args):  # honours the predicate, as Postgres does
            self.calls.append((sql, args))
            wanted = bound_tenants(sql, args)
            return stored if not wanted or str(wanted[0]) == str(stored["tenant_id"]) else None

    patch_acquire(monkeypatch, se, Database())
    with pytest.raises(HTTPException) as refused:
        await se.get_security_event(
            event_id=EVENT_ID, current_user=caller("tenant_admin", str(TENANT_A)), db_pool=object()
        )
    # Not 403: a 403 would reveal that another account's event with this id exists.
    assert refused.value.status_code == 404


async def test_get_security_event_platform_admin_keeps_the_id_only_lookup(monkeypatch):
    conn = Conn(default_row=event_row(TENANT_B))
    acquired = patch_acquire(monkeypatch, se, conn)
    out = await se.get_security_event(
        event_id=EVENT_ID, current_user=caller("platform_admin", str(TENANT_A)), db_pool=object()
    )
    [(sql, args)] = conn.calls
    assert bound_tenants(sql, args) == [] and args == (EVENT_ID,)
    assert acquired == [None]
    assert str(out.tenant_id) == str(TENANT_B)


# -- calls.py: every campaigns join (and the superseding-call probe) names the account -------


@pytest.mark.parametrize("filtered", [False, True], ids=["unfiltered", "campaign-and-direction"])
async def test_live_calls_join_campaigns_within_the_tenant(monkeypatch, filtered):
    conn = Conn()
    acquired = patch_acquire(monkeypatch, calls_module, conn)
    await calls_module.list_live_calls(
        campaign_id=CAMPAIGN if filtered else None,
        direction="inbound" if filtered else None,
        recent_window_seconds=60,
        current_user=user(),
        db_client=DB_CLIENT,
    )
    ((sql, args),) = conn.calls
    assert [tenant for tenant in acquired] == [str(TENANT_A)]
    assert bound_tenants(sql, args) == [str(TENANT_A)]
    assert joins_of(sql, "campaigns camp") == ["camp.id=c.campaign_id AND camp.tenant_id=c.tenant_id"]


@pytest.mark.parametrize("filtered", [False, True], ids=["unfiltered", "campaign"])
async def test_rejected_inbound_calls_join_campaigns_within_the_tenant(monkeypatch, filtered):
    conn = Conn()
    patch_acquire(monkeypatch, calls_module, conn)
    await calls_module.list_rejected_inbound_calls(
        page=1, page_size=50, campaign_id=CAMPAIGN if filtered else None,
        current_user=user(), db_client=DB_CLIENT,
    )
    ((sql, args),) = conn.calls
    assert args[0] == TENANT_A
    assert tight(sql).count("r.tenant_id=$1") == 1 and tight(sql).count("c.tenant_id=$1") == 1
    assert joins_of(sql, "campaigns camp") == [
        "camp.id=r.campaign_id AND camp.tenant_id=r.tenant_id",
        "camp.id=c.campaign_id AND camp.tenant_id=c.tenant_id",
    ]


@pytest.fixture
def no_minutes_lookup(monkeypatch):
    async def minutes(_tenant):
        return SimpleNamespace(exhausted=False, state="known")

    monkeypatch.setattr("app.domain.services.minutes_quota.tenant_minutes_status", minutes)


@pytest.mark.parametrize("filtered", [False, True], ids=["unfiltered", "campaign"])
async def test_outbound_call_issues_stay_within_the_tenant_in_every_relation(monkeypatch, no_minutes_lookup, filtered):
    conn = Conn()
    patch_acquire(monkeypatch, calls_module, conn)
    await calls_module.list_call_issues(
        campaign_id=str(CAMPAIGN) if filtered else None,
        window_minutes=60, direction="outbound", current_user=user(), db_client=DB_CLIENT,
    )
    sql, args = conn.calls[0]
    assert bound_tenants(sql, args) == [str(TENANT_A)]
    assert joins_of(sql, "campaigns camp") == ["camp.id=dj.campaign_id AND camp.tenant_id=dj.tenant_id"]
    superseding = re.search(r"FROM calls c2 WHERE (.*?)\)", tight(sql)).group(1)
    assert "c2.tenant_id=dj.tenant_id" in superseding, superseding


# -- recordings.list_recordings ---------------------------------------------------------------


@pytest.mark.parametrize("call_filter", [None, str(CALL)], ids=["all-calls", "one-call"])
async def test_recording_list_joins_calls_within_the_tenant(monkeypatch, call_filter):
    conn = Conn()
    patch_acquire(monkeypatch, recordings, conn)
    await recordings.list_recordings(
        call_id=call_filter, page=1, page_size=10, current_user=user(), db_client=DB_CLIENT,
    )
    (listing, list_args), (count, count_args) = conn.calls
    assert bound_tenants(listing, list_args) == [str(TENANT_A)] == bound_tenants(count, count_args)
    assert joins_of(listing, "calls c") == ["c.id=r.call_id AND c.tenant_id=r.tenant_id"]


# -- lead_capture_service.missing_required: the field-definitions join ------------------------


@pytest.mark.parametrize("tenant", TENANTS, ids=IDS)
async def test_missing_required_joins_field_definitions_within_the_calls_tenant(monkeypatch, tenant):
    from app.domain.services.lead_capture_service import LeadCaptureService

    conn = Conn({"FROM calls c JOIN campaign_lead_fields f": []})
    patch_acquire(monkeypatch, ACQUIRE_TARGET, conn)
    service = LeadCaptureService(object())
    service.details_for_call = AsyncMock(return_value=[])
    assert await service.missing_required(str(tenant), str(CALL)) == []
    sql, args = only(conn.calls, "FROM calls c JOIN campaign_lead_fields f")
    assert bound_tenants(sql, args) == [str(tenant)]
    assert joins_of(sql, "campaign_lead_fields f") == ["f.campaign_id=c.campaign_id AND f.tenant_id=c.tenant_id"] or \
        "f.tenant_id=c.tenant_id" in tight(sql)


# -- campaign_test_ws._finalise_test_call -----------------------------------------------------


@pytest.mark.parametrize("tenant", TENANTS, ids=IDS)
async def test_finalising_a_test_call_names_the_tenant(monkeypatch, tenant):
    conn = Conn()
    patch_acquire(monkeypatch, ACQUIRE_TARGET, conn)
    await campaign_test_ws._finalise_test_call(
        SimpleNamespace(db_pool=object()), str(tenant), str(CALL), time.time() - 3
    )
    ((sql, args),) = conn.calls
    assert bound_tenants(sql, args) == [tenant], f"no tenant predicate bound to the session's tenant\n{sql}\n{args}"
    assert args[0] == CALL


# -- lead_details.set_lead_fields: the replace-all DELETE -------------------------------------


@pytest.mark.parametrize("tenant", TENANTS, ids=IDS)
async def test_lead_field_replace_all_delete_names_the_callers_tenant(monkeypatch, tenant):
    from app.api.v1.endpoints import lead_details

    conn = Conn({"FROM campaigns": {"system_prompt": "", "script_config": {}}})
    seen = patch_acquire(monkeypatch, ACQUIRE_TARGET, conn)
    monkeypatch.setattr(lead_details, "get_container", lambda: SimpleNamespace(is_initialized=True, db_pool=object()))
    monkeypatch.setattr(lead_details, "_service", lambda: SimpleNamespace(fields_for_campaign=AsyncMock(return_value=[])))
    await lead_details.set_lead_fields(CAMPAIGN, [], current_user=SimpleNamespace(tenant_id=str(tenant)))
    assert seen == [str(tenant)]
    sql, args = only(conn.calls, "DELETE FROM campaign_lead_fields")
    assert bound_tenants(sql, args) == [str(tenant)], f"{sql} {args}"
    assert CAMPAIGN in args


# -- credential_resolver: the last_used_at touch ----------------------------------------------


class PlainEncryption:
    def decrypt(self, _ciphertext):
        return "provider-key"


@pytest.mark.parametrize("tenant", ["tenant-a-id", "tenant-b-id"])
async def test_credential_last_used_touch_names_the_tenant_that_owns_the_row(monkeypatch, tenant):
    import app.domain.services.credential_resolver as module

    conn = Conn(default_row={"id": AI_CRED_ROW_ID, "encrypted_key": "c" * 10})
    patch_acquire(monkeypatch, module, conn)
    resolver = module.CredentialResolver(db_pool=object(), encryption_service=PlainEncryption())
    outcome, material = await resolver._resolve_tenant(
        provider="groq", tenant_id=tenant, credential_kind="api_key")
    assert outcome == module._FOUND and material is not None
    sql, args = only(conn.calls, "SET last_used_at = NOW()")
    assert bound_tenants(sql, args) == [tenant], f"{sql} {args}"
    assert args[0] == AI_CRED_ROW_ID


# admin/media._resume_media_deletion_intent is deliberately NOT changed: its update is reached only by a
# platform administrator, by the id of a row just read, and the only tenant value at hand is that row's own,
# which could never reject anything. A predicate that cannot fail is not a lock, so it stays on the list.


# -- connector_lifecycle: the connectors writes after the locked read --------------------------


class Audit:
    async def lock_transaction(self, conn):
        return None

    async def log_in_transaction(self, conn, **entry):
        return uuid4()


def parent_row(status):
    return {"id": UUID(CONNECTOR), "tenant_id": TENANT_A, "type": "calendar", "provider": "google_calendar",
            "status": status, "config": {}, "created_at": NOW}


@pytest.fixture
def connectors(monkeypatch):
    conn = Conn({"SELECT * FROM connectors WHERE id=$1 AND tenant_id=$2 FOR UPDATE": parent_row("active")})
    patch_acquire(monkeypatch, lifecycle_module, conn)
    life = ConnectorLifecycle(SimpleNamespace(pool=object()), actor=ConnectorActor.system("second_lock_test"),
                              audit_logger=Audit())
    return life, conn


@pytest.mark.parametrize("tenant", [str(TENANT_A), str(TENANT_B)], ids=IDS)
async def test_update_config_writes_only_the_callers_connector(connectors, tenant):
    life, conn = connectors
    config = await life.update_config(tenant, CONNECTOR, {"log_calls": False}, provider="google_calendar")
    assert config == {"log_calls": False}
    sql, args = only(conn.calls, "UPDATE connectors SET config=")
    assert bound_tenants(sql, args) == [UUID(tenant)]
    assert UUID(CONNECTOR) in args


@pytest.mark.parametrize("tenant", [str(TENANT_A), str(TENANT_B)], ids=IDS)
async def test_reject_pending_closes_only_the_callers_connector(connectors, tenant):
    life, conn = connectors
    conn.answers["UPDATE connectors SET status='error'"] = UUID(CONNECTOR)
    await life.reject_pending(tenant, CONNECTOR)
    sql, args = only(conn.calls, "UPDATE connectors SET status='error'")
    assert bound_tenants(sql, args) == [UUID(tenant)]
    assert UUID(CONNECTOR) in args and "status='pending'" in sql


@pytest.mark.parametrize("tenant", [str(TENANT_A), str(TENANT_B)], ids=IDS)
async def test_disable_marks_revocation_pending_for_the_callers_connector_only(connectors, tenant):
    life, conn = connectors

    async def never_called(*_args, **_kwargs):
        raise AssertionError("no provider revocation is expected without tokens")

    await life.disable(tenant, CONNECTOR, revoke_token=never_called)
    sql, args = only(conn.calls, "UPDATE connectors SET provider_revocation_status='pending'")
    assert bound_tenants(sql, args) == [UUID(tenant)]
    assert UUID(CONNECTOR) in args


@pytest.mark.parametrize("tenant", [str(TENANT_A), str(TENANT_B)], ids=IDS)
async def test_activate_installs_the_grant_on_the_callers_connector_only(connectors, tenant):
    life, conn = connectors
    conn.answers.update({
        "SELECT * FROM connectors WHERE tenant_id=$1 AND type=$2": [dict(parent_row("pending"))],
        "INSERT INTO connector_accounts": {"id": uuid4(), "credential_generation": 1},
    })
    await life.activate(tenant, CONNECTOR, "google_calendar", "calendar",
                        {"access_token_encrypted": "enc"}, {"scopes": ["a"]})
    sql, args = only(conn.calls, "UPDATE connectors SET status='active'")
    assert bound_tenants(sql, args) == [UUID(tenant)]
    assert UUID(CONNECTOR) in args and "provider_revocation_status='not_requested'" in sql
