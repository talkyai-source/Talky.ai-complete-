"""HTTP behaviour: the inbound campaign routes that change or probe state.

The real router, permission dependency and service run; only the database is a
small in-memory stand-in that applies the workspace predicate each query sends.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.dependencies import CurrentUser, get_current_user, get_db_pool
from app.api.v1.endpoints.inbound_campaigns import router

from tests.unit.test_route_behaviour_a_support import FakePool

TENANT = "11111111-1111-1111-1111-111111111111"
OTHER_TENANT = "99999999-9999-9999-9999-999999999999"
USER = "22222222-2222-2222-2222-222222222222"
CONFIG = "33333333-3333-3333-3333-333333333333"
CAMPAIGN = "44444444-4444-4444-4444-444444444444"
TRUNK = "55555555-5555-5555-5555-555555555555"
ASSIGNMENT = "66666666-6666-6666-6666-666666666666"
PHONE = "77777777-7777-7777-7777-777777777777"
DID = "+12025550123"
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
ALL = ("inbound:read", "inbound:manage", "inbound:assign", "inbound:controls")
BASE = "/api/v1/inbound-campaigns"


class World:
    """One workspace's inbound records; ``owner`` says whose they are."""

    def __init__(self, *, owner=TENANT, status="paused", assignment_status="paused", exists=True):
        self.owner = owner
        self.grants = list(ALL)
        self.exists = exists
        self.operations: dict[tuple, dict] = {}
        self.assigned_to = None
        self.controls = {"inbound_enabled": False, "version": 3, "reason": "off",
                         "updated_at": NOW}
        self.campaign = {"id": CAMPAIGN, "tenant_id": owner, "direction": "inbound",
                         "status": "running", "calling_config": {}}
        self.bundle = {
            "tenant_id": owner, "config_id": CONFIG, "name": "Front desk",
            "config_status": status, "config_version": 4, "config_checksum": "abc",
            "canonical_did": DID, "address": DID, "address_kind": "did", "extension": None,
            "assignment_id": ASSIGNMENT, "assignment_status": assignment_status,
            "assignment_version": 2, "campaign_id": CAMPAIGN,
            "campaign_name": "Front desk", "sip_trunk_id": TRUNK, "sip_trunk_name": "Main",
            "opening_mode": "caller_first", "greeting": "Hello", "created_at": NOW,
            "updated_at": NOW, "campaign_direction": "inbound", "campaign_status": "running",
            "tenant_status": "active", "subscription_status": "active",
            "tenant_inbound_enabled": True, "platform_inbound_enabled": True,
            "platform_settlement_enabled": True, "platform_recording_enabled": True,
            "platform_transfer_enabled": True, "system_prompt": "Ask one question at a time.",
            "script_config": {}, "tenant_ai_config_id": CONFIG, "llm_provider": "groq",
            "llm_model": "llama", "stt_provider": "deepgram", "stt_model": "nova-3",
            "voice_id": "voice-1", "tts_provider": "cartesia", "tts_model": "sonic-2",
            "tenant_tts_provider": "cartesia", "tenant_tts_model": "sonic-3",
            "tenant_pipeline_mode": "cascaded", "phone_status": "verified",
            "trunk_active": True, "trunk_direction": "inbound",
            "trunk_metadata": {"register": False}, "trunk_live_registration_status": "loaded",
            "trunk_live_status_detail": None,
            "trunk_live_status_checked_at": datetime.now(timezone.utc),
            "minutes_allocated": 100, "concurrency_policy_ready": True,
            "active_did_conflict": False, "timezone": "UTC",
            "business_hours": {"weekly_schedule": [], "after_hours_message": "Leave a message."},
            "after_hours_action": "hangup", "transfer_number": None,
            "recording_enabled": False, "consent_message": None, "qualification_config": {},
        }
        self.pool = FakePool(self.handle)

    def writes(self):
        """Changes to domain tables (idempotency bookkeeping excluded)."""
        return [
            sql for _, sql, _ in self.pool.statements
            if sql.startswith(("INSERT", "UPDATE")) and "idempotency" not in sql
        ]

    def handle(self, kind, sql, args):  # noqa: C901 - one query per branch
        if "FROM user_permissions" in sql:
            return [{"name": name} for name in self.grants]
        if "INSERT INTO inbound_operation_idempotency" in sql:
            key = args[1:4]
            if key in self.operations:
                return None
            self.operations[key] = {"request_hash": args[4], "response_body": None,
                                    "status_code": None}
            return {"id": 1}
        if "SELECT request_hash, response_body" in sql:
            return self.operations.get(args)
        if "UPDATE inbound_operation_idempotency" in sql:
            self.operations[args[:3]].update(response_body=args[3], status_code=args[4])
            return None

        # -- tenant controls
        if "SELECT * FROM tenant_inbound_controls" in sql:
            return dict(self.controls) if args == (self.owner,) else None
        if "UPDATE tenant_inbound_controls" in sql:
            assert args[0] == self.owner
            self.controls.update(inbound_enabled=args[1], reason=args[2],
                                 version=self.controls["version"] + 1)
            return dict(self.controls)

        # -- base campaign, trunk, number
        if sql.startswith(("SELECT * FROM campaigns", "SELECT id, direction, status FROM campaigns")):
            return dict(self.campaign) if args == (CAMPAIGN, self.owner) else None
        if "FROM tenant_sip_trunks WHERE" in sql:
            if args != (self.owner, TRUNK):
                return None
            return {"id": TRUNK, "trunk_name": "Main", "direction": "inbound",
                    "is_active": True, "auth_username": None, "metadata": {}}
        if "FROM tenant_phone_numbers" in sql:
            return {"id": PHONE, "status": "verified"} if args == (self.owner, DID) else None
        if "FROM inbound_did_assignments WHERE canonical_did" in sql:
            return self.assigned_to
        if "SELECT id FROM inbound_campaign_configs" in sql:
            return None

        # -- the config and its assignment
        if "version, status FROM inbound_campaign_configs" in sql:
            if args != (CONFIG, self.owner):
                return None
            return {"id": CONFIG, "version": self.bundle["config_version"],
                    "status": self.bundle["config_status"]}
        if "SELECT * FROM inbound_did_assignments WHERE config_id" in sql:
            return {"id": ASSIGNMENT, "status": self.bundle["assignment_status"],
                    "version": self.bundle["assignment_version"]}
        if "FROM inbound_campaign_configs cfg" in sql:
            if not self.exists or args != (CONFIG, self.owner):
                return None
            return dict(self.bundle)
        if "INSERT INTO inbound_campaign_configs" in sql:
            self.exists = True
            self.bundle.update(tenant_id=args[0], campaign_id=args[1], name=args[2],
                               config_status="draft", config_version=1)
            return {"id": CONFIG}
        if "INSERT INTO inbound_did_assignments" in sql:
            return {"id": ASSIGNMENT}
        if "UPDATE inbound_campaign_configs SET name" in sql:
            assert args[:2] == (CONFIG, self.owner)
            self.bundle.update(name=args[2], greeting=args[4],
                               config_version=self.bundle["config_version"] + 1)
            return {"version": self.bundle["config_version"]}
        if "UPDATE inbound_campaign_configs SET status" in sql:
            assert args[:2] == (CONFIG, self.owner)
            self.bundle.update(config_status=args[2],
                               config_version=self.bundle["config_version"] + 1)
            return {"version": self.bundle["config_version"], "status": args[2],
                    "updated_at": NOW}
        if "UPDATE inbound_did_assignments SET status=" in sql:
            assert args[:2] == (ASSIGNMENT, self.owner)
            new = sql.split("SET status='")[1].split("'")[0]
            self.bundle.update(assignment_status=new,
                               assignment_version=self.bundle["assignment_version"] + 1)
            return {"id": ASSIGNMENT, "version": self.bundle["assignment_version"], "status": new}
        if sql.startswith("UPDATE campaigns SET status"):
            assert args[:2] == (CAMPAIGN, self.owner)
            self.campaign["status"] = args[2] if len(args) > 2 else "running"
        return None


def _send(world, method, path, *, body=None, key="request-key-0001", signed_in=True,
          params=None):
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_db_pool] = lambda: world.pool
    if signed_in:
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            id=USER, email="person@example.com", tenant_id=TENANT, role="tenant_admin"
        )
    return TestClient(app, raise_server_exceptions=False).request(
        method, BASE + path, json=body, params=params,
        headers={"Idempotency-Key": key} if key else {},
    )


CREATE = {"name": "Front desk", "did_number": DID, "campaign_id": CAMPAIGN,
          "sip_trunk_id": TRUNK}
CONTROLS = {"inbound_enabled": True, "expected_version": 3, "reason": "Ready to answer"}
EDIT = {"expected_version": 4, "name": "Reception", "greeting": "Good morning"}
VERSION = {"expected_version": 4}

ROUTES = [
    ("POST", "/", CREATE, "inbound:manage"),
    ("POST", "/", CREATE, "inbound:assign"),
    ("PATCH", "/controls", CONTROLS, "inbound:controls"),
    ("GET", "/dids/availability", None, "inbound:read"),
    ("PATCH", f"/{CONFIG}", EDIT, "inbound:manage"),
    ("PUT", f"/{CONFIG}", EDIT, "inbound:manage"),
    ("POST", f"/{CONFIG}/activate", VERSION, "inbound:manage"),
    ("POST", f"/{CONFIG}/archive", VERSION, "inbound:manage"),
    ("POST", f"/{CONFIG}/deactivate", VERSION, "inbound:manage"),
    ("POST", f"/{CONFIG}/pause", VERSION, "inbound:manage"),
]


@pytest.mark.parametrize("method, path, body, permission", ROUTES)
def test_no_route_answers_without_a_sign_in(method, path, body, permission):
    world = World()
    response = _send(world, method, path, body=body, signed_in=False, params={"did_number": DID})

    assert response.status_code == 401
    assert world.pool.statements == []


@pytest.mark.parametrize("method, path, body, permission", ROUTES)
def test_each_route_needs_its_permission_from_the_database(method, path, body, permission):
    world = World()
    # Everything except the one permission under test; the token role is admin.
    world.grants = [name for name in ALL if name != permission]
    response = _send(world, method, path, body=body, params={"did_number": DID})

    assert response.status_code == 403
    assert response.json()["detail"] == {"code": "permission_denied", "required": permission}
    assert world.writes() == []


@pytest.mark.parametrize(
    "method, path, body",
    [(m, p, b) for m, p, b, _ in ROUTES if CONFIG in p],
)
def test_another_workspaces_config_is_not_found(method, path, body):
    world = World(owner=OTHER_TENANT)
    response = _send(world, method, path, body=body)

    assert response.status_code == 404, response.text
    assert world.writes() == []


@pytest.mark.parametrize(
    "method, path, body",
    [(m, p, b) for m, p, b, _ in ROUTES if CONFIG in p],
)
def test_a_stale_version_changes_nothing(method, path, body):
    world = World()
    world.bundle["config_version"] = 5
    response = _send(world, method, path, body=body)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "version_conflict"
    assert world.writes() == []


# -- POST /inbound-campaigns/ -------------------------------------------------

def test_create_binds_the_verified_number_and_leaves_it_paused():
    world = World(exists=False)
    response = _send(world, "POST", "/", body=CREATE)

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["id"], body["tenant_id"], body["status"]) == (CONFIG, TENANT, "draft")
    assignment = world.pool.matching("INSERT INTO inbound_did_assignments")[0]
    assert assignment[2] == (TENANT, PHONE, CAMPAIGN, CONFIG, TRUNK, DID, None, USER)
    assert "'paused'" in assignment[1]
    audit = world.pool.matching("INSERT INTO inbound_audit_events")[0][2]
    assert audit[:3] == (TENANT, "inbound_campaign_created", USER)

    replay = _send(world, "POST", "/", body=CREATE)
    assert replay.status_code == 201
    assert replay.json()["id"] == CONFIG
    assert len(world.pool.matching("INSERT INTO inbound_campaign_configs")) == 1


def test_create_refuses_another_workspaces_campaign():
    world = World(owner=OTHER_TENANT, exists=False)
    response = _send(world, "POST", "/", body=CREATE)

    assert response.status_code == 404
    assert world.writes() == []


def test_create_refuses_a_number_that_already_has_an_assignment():
    world = World(exists=False)
    world.assigned_to = {"id": ASSIGNMENT, "tenant_id": OTHER_TENANT, "status": "active"}
    response = _send(world, "POST", "/", body=CREATE)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "did_assignment_conflict"
    assert world.writes() == []


@pytest.mark.parametrize("key", [None, "short"])
def test_create_needs_a_usable_request_key(key):
    world = World(exists=False)
    response = _send(world, "POST", "/", body=CREATE, key=key)

    assert response.status_code == (422 if key is None else 400)
    assert world.writes() == []


# -- PATCH /inbound-campaigns/controls ----------------------------------------

def test_controls_switch_is_written_for_the_callers_workspace_only():
    world = World()
    response = _send(world, "PATCH", "/controls", body=CONTROLS)

    assert response.status_code == 200, response.text
    assert response.json()["inbound_enabled"] is True
    assert response.json()["version"] == 4
    assert world.pool.matching("UPDATE tenant_inbound_controls")[0][2] == (
        TENANT, True, "Ready to answer", USER, 3,
    )
    audit = world.pool.matching("INSERT INTO inbound_audit_events")[0][2]
    assert audit[:2] == (TENANT, "tenant_inbound_controls_changed")


def test_controls_refuse_a_stale_version():
    world = World()
    response = _send(world, "PATCH", "/controls", body={**CONTROLS, "expected_version": 2})

    assert response.status_code == 409
    assert world.controls["inbound_enabled"] is False
    assert world.writes() == []


# -- GET /inbound-campaigns/dids/availability ---------------------------------

@pytest.mark.parametrize(
    "holder, available, reason, shown_id",
    [
        (None, True, "available", None),
        (TENANT, False, "already_assigned_to_tenant", ASSIGNMENT),
        (OTHER_TENANT, False, "reassignment_required", None),
    ],
)
def test_availability_never_names_another_workspaces_assignment(holder, available, reason,
                                                                shown_id):
    world = World()
    if holder:
        world.assigned_to = {"id": ASSIGNMENT, "tenant_id": holder, "status": "active"}
    response = _send(world, "GET", "/dids/availability", params={"did_number": DID})

    assert response.status_code == 200
    body = response.json()
    assert (body["available"], body["reason"]) == (available, reason)
    assert body["conflicting_assignment_id"] == shown_id
    assert world.pool.matching("FROM tenant_phone_numbers")[0][2] == (TENANT, DID)


def test_availability_answers_nothing_about_a_number_not_owned():
    world = World(owner=OTHER_TENANT)
    response = _send(world, "GET", "/dids/availability", params={"did_number": DID})

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "did_not_verified"
    assert world.pool.matching("FROM inbound_did_assignments") == []


# -- PATCH and PUT /inbound-campaigns/{config_id} -----------------------------

@pytest.mark.parametrize("method", ["PATCH", "PUT"])
def test_edit_saves_the_change_and_keeps_the_rest(method):
    world = World()
    response = _send(world, method, f"/{CONFIG}", body=EDIT)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["name"], body["greeting"], body["version"]) == ("Reception", "Good morning", 5)
    assert body["did_number"] == DID
    update = world.pool.matching("UPDATE inbound_campaign_configs SET name")[0][2]
    assert update[:3] == (CONFIG, TENANT, "Reception")
    assert update[-2:] == (USER, 4)
    assert world.pool.matching("UPDATE inbound_did_assignments") == []


@pytest.mark.parametrize("method", ["PATCH", "PUT"])
def test_an_active_campaign_must_be_paused_before_editing(method):
    world = World(status="active", assignment_status="active")
    response = _send(world, method, f"/{CONFIG}", body=EDIT)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "pause_before_edit"
    assert world.writes() == []


def test_a_number_change_is_not_accepted_through_edit():
    world = World()
    response = _send(world, "PATCH", f"/{CONFIG}",
                     body={"expected_version": 4, "did_number": "+12025550199"})

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "assignment_workflow_required"
    assert world.writes() == []


# -- activate, pause, deactivate, archive -------------------------------------

@pytest.mark.parametrize(
    "action, before, assignment_before, after, campaign_after",
    [
        ("activate", "paused", "paused", "active", "running"),
        ("pause", "active", "active", "paused", "paused"),
        ("deactivate", "active", "active", "paused", "paused"),
        ("archive", "paused", "paused", "archived", "cancelled"),
    ],
)
def test_lifecycle_moves_the_config_and_its_number(action, before, assignment_before, after,
                                                   campaign_after):
    world = World(status=before, assignment_status=assignment_before)
    response = _send(world, "POST", f"/{CONFIG}/{action}", body=VERSION)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["assignment_status"], body["version"]) == (after, after, 5)
    assert world.campaign["status"] == campaign_after
    audit = world.pool.matching("INSERT INTO inbound_audit_events")[0][2]
    assert audit[:3] == (TENANT, f"inbound_campaign_{after}", USER)


def test_activation_is_refused_while_something_is_not_ready():
    world = World()
    world.bundle["phone_status"] = "pending_verification"
    response = _send(world, "POST", f"/{CONFIG}/activate", body=VERSION)

    assert response.status_code == 409
    blockers = response.json()["detail"]["readiness"]["blockers"]
    assert "did_verified" in {item["code"] for item in blockers}
    assert world.writes() == []


def test_an_active_campaign_cannot_be_archived():
    world = World(status="active", assignment_status="active")
    response = _send(world, "POST", f"/{CONFIG}/archive", body=VERSION)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "pause_before_archive"
    assert world.writes() == []


@pytest.mark.parametrize("action", ["pause", "deactivate", "activate"])
def test_a_quarantined_number_cannot_be_moved_by_the_workspace(action):
    world = World(assignment_status="quarantined")
    response = _send(world, "POST", f"/{CONFIG}/{action}", body=VERSION)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "assignment_quarantined"
    assert world.writes() == []
