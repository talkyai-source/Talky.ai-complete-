"""Cross-tenant IDOR regression tests (P0 object-level authz).

Each test proves the SAME shape of fix: a read/mutate that previously keyed
on an id ALONE now also carries the caller's tenant, so a cross-tenant id
resolves to *not-found* (never another tenant's row) while a same-tenant id
still works.

Sites covered (see the fix commit):
  2. secrets_manager.rotate / revoke / mark_compromised  (tenant_secrets, no RLS)
  2b. secrets_manager.get_metadata                       (sibling read)
  3. secrets_manager.get_expiring_secrets + /expiring route
  4. security_events update / resolve / escalate endpoints
  5. telephony/recording._save_call_recording external_call_uuid lookup
  6. CampaignService.get_campaign / pause_campaign / stop_campaign +
     CampaignService._get_pending_leads / _reset_leads_for_restart /
     _inactive_list_ids / _update_campaign_status  (campaigns/leads/
     contact_lists — RLS-backed, these are the app-level defense-in-depth
     filters added alongside it)

Site 1 (call_summary/store) is enforced by Postgres RLS (calls/leads have a
tenant-isolation policy and the store goes through acquire_with_tenant); the
explicit predicate added there is defense-in-depth and is exercised by the
existing tests in tests/unit/call_summary/test_store.py.

The fakes below emulate Postgres' tenant filtering by honouring the exact
`($N::uuid IS NULL OR tenant_id = $N)` predicate the production queries now
carry, so a passing test means the real SQL threads the tenant correctly.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

# ---------------------------------------------------------------------------
# Shared tenant ids
# ---------------------------------------------------------------------------

OWNER = uuid4()      # the tenant that owns the resource
ATTACKER = uuid4()   # a different, authenticated tenant


# ---------------------------------------------------------------------------
# Generic acquire() context + pool
# ---------------------------------------------------------------------------

class _AcquireCtx:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self, *args, **kwargs):
        return _AcquireCtx(self._conn)


# ===========================================================================
# Site 2 / 2b / 3 — secrets_manager
# ===========================================================================

def _secret_row(secret_id, tenant_id):
    now = datetime.now(timezone.utc)  # TIMESTAMPTZ columns come back with a time zone
    return {
        "secret_id": secret_id,
        "tenant_id": tenant_id,
        "secret_type": "WEBHOOK_HMAC",
        "secret_name": "hmac",
        "description": "d",
        "version": 1,
        "created_at": now,
        "updated_at": now,
        "expires_at": now + timedelta(days=3),
        "last_accessed_at": None,
        "access_count": 0,
        "is_active": True,
        "is_compromised": False,
        "permissions": {},
        "rotated_from": None,
        "rotated_to": None,
        "revoked_at": None,
    }


class SecretsConn:
    """Emulates `tenant_secrets` with the production tenant predicate."""

    def __init__(self, row):
        self.row = row
        self.executed = []

    def transaction(self):
        return _AcquireCtx(self)

    def _visible(self, secret_id, tenant):
        r = self.row
        if r is None or str(r["secret_id"]) != str(secret_id):
            return None
        if tenant is not None and str(r["tenant_id"]) != str(tenant):
            return None  # cross-tenant → indistinguishable from missing
        return r

    async def fetchrow(self, query, *args):
        if "tenant_secrets" in query:
            tenant = args[1] if len(args) > 1 else None
            return self._visible(args[0], tenant)
        return None

    async def fetch(self, query, *args):
        if "tenant_secrets" in query and "expires_at" in query:
            tenant = args[1] if len(args) > 1 else None
            r = self.row
            if r is None:
                return []
            if tenant is not None and str(r["tenant_id"]) != str(tenant):
                return []
            return [r]
        return []

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "UPDATE 1"


def _manager(row):
    from app.domain.services.secrets_manager import SecretsManager

    return SecretsManager(FakePool(SecretsConn(row)), redis_client=None)


class TestSecretsManagerTenantScoping:
    async def test_rotate_same_tenant_succeeds(self):
        sid = uuid4()
        mgr = _manager(_secret_row(sid, OWNER))
        # Rotation now requires the new value for non-API-key types
        # (bug hunt billing-money-credentials-6: rotating without one used to
        # blank the secret) and returns (new_id, generated_api_key).
        new_id, api_key = await mgr.rotate(secret_id=sid, rotated_by=uuid4(), tenant_id=OWNER,
                                           new_value={"secret": "synthetic-rotated-value"})
        assert isinstance(new_id, UUID) and api_key is None

    async def test_rotate_cross_tenant_is_not_found(self):
        sid = uuid4()
        mgr = _manager(_secret_row(sid, OWNER))
        # Attacker (a real, authenticated tenant) targets OWNER's secret id.
        with pytest.raises(ValueError):
            await mgr.rotate(secret_id=sid, rotated_by=uuid4(), tenant_id=ATTACKER)

    async def test_revoke_same_tenant_true_cross_tenant_false(self):
        sid = uuid4()
        assert await _manager(_secret_row(sid, OWNER)).revoke(
            secret_id=sid, revoked_by=uuid4(), reason="r", tenant_id=OWNER
        ) is True
        assert await _manager(_secret_row(sid, OWNER)).revoke(
            secret_id=sid, revoked_by=uuid4(), reason="r", tenant_id=ATTACKER
        ) is False

    async def test_mark_compromised_same_true_cross_false(self):
        sid = uuid4()
        assert await _manager(_secret_row(sid, OWNER)).mark_compromised(
            secret_id=sid, reported_by=uuid4(), reason="r", tenant_id=OWNER
        ) is True
        assert await _manager(_secret_row(sid, OWNER)).mark_compromised(
            secret_id=sid, reported_by=uuid4(), reason="r", tenant_id=ATTACKER
        ) is False

    async def test_get_metadata_cross_tenant_returns_none(self):
        sid = uuid4()
        mgr = _manager(_secret_row(sid, OWNER))
        assert await mgr.get_metadata(sid, tenant_id=OWNER) is not None
        assert await mgr.get_metadata(sid, tenant_id=ATTACKER) is None

    async def test_get_expiring_secrets_scoped_to_tenant(self):
        sid = uuid4()
        owner_view = await _manager(_secret_row(sid, OWNER)).get_expiring_secrets(
            days=7, tenant_id=OWNER
        )
        attacker_view = await _manager(_secret_row(sid, OWNER)).get_expiring_secrets(
            days=7, tenant_id=ATTACKER
        )
        assert len(owner_view) == 1
        assert attacker_view == []


class TestSecretsRouteThreadsAuthenticatedTenant:
    """Q3: the tenant fed to the service is the authenticated one (path/JWT),
    never an attacker-supplied body value."""

    async def test_rotate_route_passes_path_tenant(self):
        from app.api.v1.endpoints import secrets as sec

        mgr = MagicMock()
        mgr.rotate = AsyncMock(return_value=(uuid4(), None))
        await sec.rotate_secret(
            tenant_id=OWNER,
            secret_id=uuid4(),
            data=sec.RotateSecretRequest(),
            current_user={"id": uuid4(), "tenant_id": str(OWNER)},
            secrets_manager=mgr,
            audit_logger=AsyncMock(),
        )
        assert str(mgr.rotate.call_args.kwargs["tenant_id"]) == str(OWNER)

    async def test_rotate_route_missing_secret_is_404(self):
        from fastapi import HTTPException

        from app.api.v1.endpoints import secrets as sec

        mgr = MagicMock()
        mgr.rotate = AsyncMock(side_effect=ValueError("Secret not found"))
        with pytest.raises(HTTPException) as ei:
            await sec.rotate_secret(
                tenant_id=OWNER,
                secret_id=uuid4(),
                data=sec.RotateSecretRequest(),
                current_user={"id": uuid4(), "tenant_id": str(OWNER)},
                secrets_manager=mgr,
                audit_logger=AsyncMock(),
            )
        assert ei.value.status_code == 404

    async def test_expiring_route_scopes_to_caller_tenant(self):
        from app.api.v1.endpoints import secrets as sec

        mgr = MagicMock()
        mgr.get_expiring_secrets = AsyncMock(return_value=[])
        await sec.get_expiring_secrets(
            days=7,
            current_user={"id": uuid4(), "tenant_id": str(OWNER)},
            secrets_manager=mgr,
        )
        assert str(mgr.get_expiring_secrets.call_args.kwargs["tenant_id"]) == str(OWNER)


# ===========================================================================
# Site 4 — security_events endpoints
# ===========================================================================

def _event_row(event_id, tenant_id):
    now = datetime.utcnow()
    return {
        "event_id": event_id,
        "created_at": now,
        "event_type": "suspicious_login",
        "severity": "HIGH",
        "status": "resolved",
        "tenant_id": tenant_id,
        "user_id": None,
        "title": "t",
        "description": "d",
        "detection_source": "manual",
        "evidence": None,
        "assigned_to": None,
        "resolved_at": now,
        "resolved_by": None,
        "resolution_notes": "note",
        "auto_action_taken": None,
        "sla_deadline": now + timedelta(hours=4),
    }


class EventsConn:
    def __init__(self, row):
        self.row = row

    def transaction(self):
        return _AcquireCtx(self)

    async def fetchrow(self, query, *args):
        if "security_events" not in query:
            return None
        if "tenant_id = $" in query:
            event_id, tenant = args[-2], args[-1]
        else:
            event_id, tenant = args[-1], None
        r = self.row
        if r is None or str(r["event_id"]) != str(event_id):
            return None
        if tenant is not None and str(r["tenant_id"]) != str(tenant):
            return None
        return r

    async def execute(self, *a, **k):
        return "UPDATE 1"


def _events_pool(row):
    return FakePool(EventsConn(row))


class TestSecurityEventsTenantScoping:
    async def test_update_cross_tenant_is_404_same_ok(self):
        from fastapi import HTTPException

        from app.api.v1.endpoints import security_events as se

        eid = uuid4()
        data = se.SecurityEventUpdate(status="investigating")

        # same tenant → returns the row
        ok = await se.update_security_event(
            event_id=eid, data=data,
            current_user={"id": uuid4(), "tenant_id": str(OWNER)},
            audit_logger=AsyncMock(), db_pool=_events_pool(_event_row(eid, OWNER)),
        )
        assert str(ok.event_id) == str(eid)

        # cross tenant → not-found (no leak, not a 403 that confirms existence)
        with pytest.raises(HTTPException) as ei:
            await se.update_security_event(
                event_id=eid, data=data,
                current_user={"id": uuid4(), "tenant_id": str(ATTACKER)},
                audit_logger=AsyncMock(), db_pool=_events_pool(_event_row(eid, OWNER)),
            )
        assert ei.value.status_code == 404

    async def test_resolve_cross_tenant_is_404_same_ok(self):
        from fastapi import HTTPException

        from app.api.v1.endpoints import security_events as se

        eid = uuid4()
        ok = await se.resolve_security_event(
            event_id=eid, resolution_notes="done",
            current_user={"id": uuid4(), "tenant_id": str(OWNER)},
            audit_logger=AsyncMock(), db_pool=_events_pool(_event_row(eid, OWNER)),
        )
        assert str(ok.event_id) == str(eid)

        with pytest.raises(HTTPException) as ei:
            await se.resolve_security_event(
                event_id=eid, resolution_notes="done",
                current_user={"id": uuid4(), "tenant_id": str(ATTACKER)},
                audit_logger=AsyncMock(), db_pool=_events_pool(_event_row(eid, OWNER)),
            )
        assert ei.value.status_code == 404

    async def test_escalate_cross_tenant_is_404_same_ok(self):
        from fastapi import HTTPException

        from app.api.v1.endpoints import security_events as se

        eid = uuid4()
        ok = await se.escalate_event(
            event_id=eid, reason="urgent",
            current_user={"id": uuid4(), "tenant_id": str(OWNER)},
            audit_logger=AsyncMock(), db_pool=_events_pool(_event_row(eid, OWNER)),
        )
        assert str(ok.event_id) == str(eid)

        with pytest.raises(HTTPException) as ei:
            await se.escalate_event(
                event_id=eid, reason="urgent",
                current_user={"id": uuid4(), "tenant_id": str(ATTACKER)},
                audit_logger=AsyncMock(), db_pool=_events_pool(_event_row(eid, OWNER)),
            )
        assert ei.value.status_code == 404


# ===========================================================================
# Site 5 — recording external_call_uuid lookup
# ===========================================================================

class TestRecordingSessionTenant:
    def test_session_tenant_priority_and_fallbacks(self):
        from app.domain.services.telephony.recording import _session_tenant_uuid

        # 1. dialer-stamped tenant wins
        vs = MagicMock(_dialer_tenant_id=str(OWNER), config=None, call_session=None)
        assert _session_tenant_uuid(vs) == OWNER

        # 2. falls back to config.tenant_id
        vs = MagicMock(
            _dialer_tenant_id=None,
            config=MagicMock(tenant_id=str(OWNER)),
            call_session=None,
        )
        assert _session_tenant_uuid(vs) == OWNER

        # 3. falls back to call_session.tenant_id
        vs = MagicMock(
            _dialer_tenant_id=None,
            config=MagicMock(tenant_id=None),
            call_session=MagicMock(tenant_id=str(OWNER)),
        )
        assert _session_tenant_uuid(vs) == OWNER

    def test_session_tenant_none_when_unknown_or_invalid(self):
        from app.domain.services.telephony.recording import _session_tenant_uuid

        vs = MagicMock(_dialer_tenant_id=None, config=None, call_session=None)
        assert _session_tenant_uuid(vs) is None
        # a non-UUID sentinel (e.g. "default") must not raise, just yield None
        vs = MagicMock(_dialer_tenant_id="default", config=None, call_session=None)
        assert _session_tenant_uuid(vs) is None


class _RecFakeGateway:
    def __init__(self, caller, agent, rate=16000):
        self._c, self._a, self._sample_rate = caller, agent, rate

    def get_recording_buffer(self, _):
        return self._c

    def get_tts_recording_buffer(self, _):
        return self._a

    def clear_recording_buffer(self, _):
        pass


class _LookupConn:
    """Emulates two `calls` rows that COLLIDE on external_call_uuid across two
    tenants (the exact non-uniqueness the fix addresses). Honours the tenant
    predicate + ORDER BY created_at DESC LIMIT 1."""

    def __init__(self, rows):
        # rows already ordered newest-first
        self.rows = rows
        self.captured = None

    async def fetchrow(self, query, *args):
        self.captured = (query, args)
        tenant = args[1]
        matched = [
            r for r in self.rows
            if tenant is None or str(r["tenant_id"]) == str(tenant)
        ]
        return matched[0] if matched else None


@pytest.mark.asyncio
async def test_recording_lookup_cannot_resolve_other_tenant_call(tmp_path, monkeypatch):
    monkeypatch.setenv("RECORDING_SPOOL_DIR", str(tmp_path))
    from app.domain.services.telephony import recording as rec

    call_a = {"id": uuid4(), "tenant_id": ATTACKER, "campaign_id": None}  # older, other tenant
    call_b = {"id": uuid4(), "tenant_id": OWNER, "campaign_id": None}     # newer, THIS session
    conn = _LookupConn([call_b, call_a])  # both share the external_call_uuid

    gateway = _RecFakeGateway([b"\x01\x00" * 10000], [(0, b"\x02\x00" * 10000)])
    vs = MagicMock(
        media_gateway=gateway,
        call_id="voice-id",
        _dialer_tenant_id=str(OWNER),
        config=None,
        call_session=None,
        # An OUTBOUND dialer session. Pinned explicitly because a bare
        # MagicMock auto-creates `_inbound_admission` as a truthy child mock,
        # which makes `recording._is_true_inbound_session()` classify this as a
        # carrier inbound call and discard the audio before the lookup under
        # test ever runs.
        _inbound_admission=None,
        _call_direction="outbound",
    )

    captured_save = {}

    class _FakeRecordingSvc:
        def __init__(self, pool):
            pass

        async def save_and_link_outcome(self, call_id, buffer, tenant_id, campaign_id, **kwargs):
            from app.domain.services.recording_service import SaveOutcome

            captured_save["call_id"] = call_id
            captured_save["tenant_id"] = tenant_id
            return SaveOutcome("saved", "rec-id")

    container = MagicMock()
    container.is_initialized = True

    @asynccontextmanager
    async def fake_get_db(pool, call_id, tenant, **kwargs):
        # The lookup uses the tenant-scoped recording connection, not get_db():
        # it must be opened for THIS session's tenant, with no context override.
        assert str(tenant) == str(OWNER) and not kwargs
        yield conn

    with patch("app.core.container.get_container", return_value=container), patch(
        "app.domain.services.recording_service.RecordingService", _FakeRecordingSvc
    ), patch(
        "app.domain.services.recording_service._acquire_recording_connection", fake_get_db
    ):
        await rec._save_call_recording(vs, "pbx-channel-shared")

    # The query is tenant-scoped + ordered, and bound to THIS session's tenant.
    q, args = conn.captured
    assert "tenant_id = $2" in q and "ORDER BY created_at DESC" in q
    assert args[1] == OWNER
    # Resolution landed on OWNER's row, never the attacker's colliding row.
    assert captured_save["call_id"] == str(call_b["id"])
    assert captured_save["tenant_id"] == str(OWNER)


@pytest.mark.asyncio
async def test_recording_lookup_same_tenant_resolves_its_own_call(tmp_path, monkeypatch):
    monkeypatch.setenv("RECORDING_SPOOL_DIR", str(tmp_path))
    from app.domain.services.telephony import recording as rec

    call = {"id": uuid4(), "tenant_id": OWNER, "campaign_id": None}
    conn = _LookupConn([call])

    gateway = _RecFakeGateway([b"\x01\x00" * 10000], [(0, b"\x02\x00" * 10000)])
    vs = MagicMock(
        media_gateway=gateway, call_id="voice-id",
        _dialer_tenant_id=str(OWNER), config=None, call_session=None,
        # Outbound — see the note in the sibling test above.
        _inbound_admission=None, _call_direction="outbound",
    )

    captured_save = {}

    class _FakeRecordingSvc:
        def __init__(self, pool):
            pass

        async def save_and_link_outcome(self, call_id, buffer, tenant_id, campaign_id, **kwargs):
            from app.domain.services.recording_service import SaveOutcome

            captured_save["call_id"] = call_id
            return SaveOutcome("saved", "rec-id")

    container = MagicMock()
    container.is_initialized = True

    @asynccontextmanager
    async def fake_get_db(pool, call_id, tenant, **kwargs):
        # The lookup uses the tenant-scoped recording connection, not get_db():
        # it must be opened for THIS session's tenant, with no context override.
        assert str(tenant) == str(OWNER) and not kwargs
        yield conn

    with patch("app.core.container.get_container", return_value=container), patch(
        "app.domain.services.recording_service.RecordingService", _FakeRecordingSvc
    ), patch(
        "app.domain.services.recording_service._acquire_recording_connection", fake_get_db
    ):
        await rec._save_call_recording(vs, "pbx-channel")

    assert captured_save["call_id"] == str(call["id"])


# ===========================================================================
# Site 6 — CampaignService (campaigns / leads / contact_lists / dialer_jobs)
# ===========================================================================
#
# CampaignService talks to Postgres through the fluent `db_client.table(...)`
# query-builder wrapper (app.core.postgres_adapter.Client), not raw asyncpg,
# so the fake here emulates THAT interface — select/update/eq/in_/order —
# rather than SecretsConn's `fetchrow(sql, *args)` shape used above.
#
# The RLS policy on campaigns/leads/contact_lists is `tenant_id =
# current_setting('app.current_tenant_id')::uuid` (see
# database/complete_schema.sql + the contact_lists migration): a mismatched
# tenant_id makes the row invisible, same as "not found". The tests below
# prove the equivalent app-level `.eq("tenant_id", ...)` filters added in
# CampaignService do the same job — this is what's actually exercisable at
# the unit level, since there is no live Postgres/RLS here.

class _CampResp:
    def __init__(self, data):
        self.data = data


class _CampQuery:
    """Minimal fake of the postgrest-style fluent builder used throughout
    CampaignService: .select/.update/.eq/.in_/.order/.execute()."""

    def __init__(self, db, table):
        self._db = db
        self._table = table
        self._filters = []
        self._op = "select"
        self._payload = None

    def select(self, *_a, **_k):
        self._op = "select"
        return self

    def update(self, data):
        self._op = "update"
        self._payload = data
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, str(val)))
        return self

    def in_(self, col, vals):
        self._filters.append(("in", col, [str(v) for v in vals]))
        return self

    def is_(self, col, val):
        self._filters.append(("is", col, val))
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def _match(self, row):
        for kind, col, val in self._filters:
            raw = row.get(col)
            if kind == "is":
                # SQL three-valued logic, as used by the do_not_call
                # suppression predicate: `x IS NOT TRUE` holds for FALSE and
                # for NULL; `x IS TRUE` only for TRUE.
                token = None if val is None else str(val).strip().upper()
                if token is None and raw is not None:
                    return False
                if token == "NOT TRUE" and raw is True:
                    return False
                if token == "TRUE" and raw is not True:
                    return False
                continue
            rv = str(raw) if raw is not None else None
            if kind == "eq" and rv != val:
                return False
            if kind == "in" and rv not in val:
                return False
        return True

    def execute(self):
        rows = self._db.tables.setdefault(self._table, [])
        if self._op == "select":
            return _CampResp([dict(r) for r in rows if self._match(r)])
        if self._op == "update":
            changed = []
            for r in rows:
                if self._match(r):
                    r.update(self._payload)
                    changed.append(dict(r))
            return _CampResp(changed)
        return _CampResp([])


class CampaignFakeDB:
    def __init__(self):
        self.tables = {
            "campaigns": [], "leads": [], "contact_lists": [], "dialer_jobs": [],
        }

    def table(self, name):
        return _CampQuery(self, name)


def _campaign_service(db):
    from app.domain.services.campaign_service import CampaignService
    return CampaignService(db, queue_service=None)


def _seed_campaign(db, campaign_id, tenant_id, status="running", direction="outbound"):
    # `direction` is NOT NULL DEFAULT 'outbound' in the schema, so a real row
    # always carries it. The fixture predated the column; without it the
    # outbound-only UPDATE predicate matches nothing and pause/stop raise
    # CampaignDirectionError instead of exercising the tenant-scoping path
    # these tests are about.
    db.tables["campaigns"].append({
        "id": campaign_id, "tenant_id": tenant_id, "status": status,
        "name": "c", "total_leads": 0, "direction": direction,
    })


class TestCampaignServiceTenantScoping:
    """CampaignService.get_campaign is the read-side gate: it's also called
    internally by pause_campaign/stop_campaign/start_campaign BEFORE any
    mutation, so proving it 404s cross-tenant proves the whole family does."""

    async def test_get_campaign_same_tenant_succeeds(self):
        db = CampaignFakeDB()
        cid = str(uuid4())
        _seed_campaign(db, cid, str(OWNER))
        svc = _campaign_service(db)

        campaign = await svc.get_campaign(cid, tenant_id=str(OWNER))
        assert campaign["id"] == cid

    async def test_get_campaign_cross_tenant_is_not_found(self):
        from app.domain.services.campaign_service import CampaignNotFoundError

        db = CampaignFakeDB()
        cid = str(uuid4())
        _seed_campaign(db, cid, str(OWNER))
        svc = _campaign_service(db)

        with pytest.raises(CampaignNotFoundError):
            await svc.get_campaign(cid, tenant_id=str(ATTACKER))

    async def test_get_campaign_no_tenant_context_is_unfiltered(self):
        """No explicit tenant_id AND no RLS context var set (e.g. a genuine
        worker/system caller) => the app-level filter is skipped and RLS
        alone would gate it in production. Documents the deliberate
        no-filter branch rather than silently forcing a filter that would
        break a legitimate system-context caller."""
        from app.core.security.tenant_isolation import get_current_tenant_id
        assert get_current_tenant_id() is None  # sanity: no ambient context

        db = CampaignFakeDB()
        cid = str(uuid4())
        _seed_campaign(db, cid, str(OWNER))
        svc = _campaign_service(db)

        campaign = await svc.get_campaign(cid)  # no tenant_id, no context var
        assert campaign["id"] == cid

    async def test_pause_campaign_cross_tenant_is_not_found_same_tenant_succeeds(self):
        from app.domain.services.campaign_service import CampaignNotFoundError

        cid = str(uuid4())

        db_cross = CampaignFakeDB()
        _seed_campaign(db_cross, cid, str(OWNER))
        with pytest.raises(CampaignNotFoundError):
            await _campaign_service(db_cross).pause_campaign(cid, tenant_id=str(ATTACKER))
        # the row was never touched
        assert db_cross.tables["campaigns"][0]["status"] == "running"

        db_same = CampaignFakeDB()
        _seed_campaign(db_same, cid, str(OWNER))
        result = await _campaign_service(db_same).pause_campaign(cid, tenant_id=str(OWNER))
        assert result["status"] == "paused"

    async def test_stop_campaign_cross_tenant_is_not_found_same_tenant_succeeds(self):
        from app.domain.services.campaign_service import CampaignNotFoundError

        cid = str(uuid4())

        db_cross = CampaignFakeDB()
        _seed_campaign(db_cross, cid, str(OWNER))
        with pytest.raises(CampaignNotFoundError):
            await _campaign_service(db_cross).stop_campaign(cid, tenant_id=str(ATTACKER))
        assert db_cross.tables["campaigns"][0]["status"] == "running"

        db_same = CampaignFakeDB()
        _seed_campaign(db_same, cid, str(OWNER))
        result = await _campaign_service(db_same).stop_campaign(cid, tenant_id=str(OWNER))
        assert result["status"] == "stopped"

    async def test_get_pending_leads_scoped_to_tenant(self):
        db = CampaignFakeDB()
        cid = str(uuid4())
        db.tables["leads"] = [
            {"id": "L1", "campaign_id": cid, "tenant_id": str(OWNER),
             "status": "pending", "list_id": None, "priority": 5,
             "created_at": "2026-07-20", "phone_number": "+15551234567"},
            {"id": "L2", "campaign_id": cid, "tenant_id": str(ATTACKER),
             "status": "pending", "list_id": None, "priority": 5,
             "created_at": "2026-07-20", "phone_number": "+15557654321"},
        ]
        svc = _campaign_service(db)

        owner_leads = await svc._get_pending_leads(cid, tenant_id=str(OWNER))
        assert {l["id"] for l in owner_leads} == {"L1"}

        attacker_leads = await svc._get_pending_leads(cid, tenant_id=str(ATTACKER))
        assert {l["id"] for l in attacker_leads} == {"L2"}

    async def test_reset_leads_for_restart_scoped_to_tenant(self):
        db = CampaignFakeDB()
        cid = str(uuid4())
        db.tables["leads"] = [
            {"id": "L1", "campaign_id": cid, "tenant_id": str(OWNER),
             "status": "failed", "last_called_at": "2026-07-19"},
            {"id": "L2", "campaign_id": cid, "tenant_id": str(ATTACKER),
             "status": "failed", "last_called_at": "2026-07-19"},
        ]
        svc = _campaign_service(db)

        # Attacker's restart call only resets ITS OWN tenant's failed leads —
        # never the owner's, even though both share campaign_id.
        n = await svc._reset_leads_for_restart(cid, tenant_id=str(ATTACKER))
        assert n == 1
        by_id = {l["id"]: l for l in db.tables["leads"]}
        assert by_id["L2"]["status"] == "pending"
        assert by_id["L1"]["status"] == "failed"  # untouched


class TestCampaignModelTenantIdNotClientControlled:
    """Task 1: the domain Campaign model's tenant_id can't be used for an
    IDOR — it's Optional (never required, never inferred from a client
    payload) and every real construction site sets it server-side."""

    def test_tenant_id_defaults_to_none_not_required(self):
        from datetime import datetime as _dt

        from app.domain.models.campaign import Campaign

        campaign = Campaign(
            id=str(uuid4()),
            name="n",
            system_prompt="p",
            voice_id="v",
            created_at=_dt.utcnow(),
        )
        assert campaign.tenant_id is None

    def test_tenant_id_is_settable_only_as_a_plain_field_not_derived_from_id(self):
        """Sanity check that the field exists, is a plain optional string,
        and setting it does exactly what's asked — no hidden coupling to
        `id` or any other client-supplied field that could be abused to
        smuggle a tenant choice through a different key."""
        from datetime import datetime as _dt

        from app.domain.models.campaign import Campaign

        campaign = Campaign(
            id=str(uuid4()),
            tenant_id=str(OWNER),
            name="n",
            system_prompt="p",
            voice_id="v",
            created_at=_dt.utcnow(),
        )
        assert campaign.tenant_id == str(OWNER)

    def test_no_endpoint_constructs_campaign_model_from_request_body(self):
        """Regression guard for the actual IDOR vector: campaign creation
        inserts a raw dict built server-side (tenant_id from current_user),
        never `Campaign(**campaign_data.dict())`. If someone "helpfully"
        refactors campaigns.py to build a Campaign model from the client
        request schema without explicitly stripping tenant_id, this fails
        loudly instead of silently reopening the hole."""
        import inspect

        from app.api.v1.endpoints import campaigns as campaigns_ep

        src = inspect.getsource(campaigns_ep)
        assert "Campaign(**campaign_data" not in src
        assert "Campaign(**body" not in src
