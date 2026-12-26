"""Systemic safeguard against the missing-auth-on-tenant-scoped-endpoint bug.

Background
==========
The voice-AI codebase uses Postgres RLS to scope reads to the calling
tenant. The per-request RLS context (``app.current_tenant_id``) is set
TWO ways:

1. ``TenantMiddleware`` reads the JWT claim and sets the contextvar.
   This is the primary mechanism, but BaseHTTPMiddleware's task
   isolation can strip contextvar updates from inner middlewares —
   the documented failure mode in the dependencies.py:318-324 comment.

2. ``Depends(get_current_user)`` re-sets the contextvar from the
   user's profile after authentication. This is the defense-in-depth.

Endpoints that touch a tenant-scoped table but DON'T include
``Depends(get_current_user)`` are vulnerable to mechanism #1 failing
silently — the SELECT returns 0 rows, the endpoint raises 404 / 500,
and the user sees "Campaign not found" even though their data is in
the DB. We fixed seven such endpoints on `campaigns.py` in May 2026.

This test is the safeguard. It walks every FastAPI route in the live
app, finds the ones that take a DB dependency but not an auth
dependency, and fails CI unless the route is in an explicit allowlist
(login flows, webhooks, public catalog, etc.).

Adding a new endpoint?
======================
* If it touches tenant-scoped data → add ``Depends(get_current_user)``
  (or ``Depends(require_admin)``, ``Depends(get_optional_user)``).
* If it's intentionally public (login flow, webhook callback, public
  catalog) → add (METHOD, path) to ``KNOWN_PUBLIC_ROUTES`` below
  with a one-line reason.
"""
from __future__ import annotations

import inspect

import pytest

# --- known-public allowlist ------------------------------------------
#
# Each entry is (METHOD, exact_path) plus the reason it's intentionally
# auth-free. Reasons must be defensible — anything that touches
# tenant-scoped data SHOULD have an auth dep. The categories below are
# the only ones approved as auth-free.

# Pre-authentication flows: the user is creating their session.
_AUTH_FLOWS = {
    "GET /api/v1/auth/appsumo/offer": "Approved tier limits and whether activations are open, with no buyer or tenant data",
    "GET /api/v1/auth/appsumo/redeem": "Starts a one-time sign-in challenge, with no workspace access",
    "GET /api/v1/auth/appsumo/callback": "Browser state and partner proof create a ticket only, never an account grant",
    "POST /api/v1/auth/appsumo/logout": "A signed subject event invalidates only outstanding partner confirmations",
    "POST /api/v1/auth/login": "session-creating; can't require session",
    "POST /api/v1/auth/register": "registration creates the user",
    "POST /api/v1/auth/passkey-check": "passkey availability probe (anon)",
    "POST /api/v1/auth/signup/start": "signup flow, pre-auth",
    "POST /api/v1/auth/signup/complete": "signup completion, pre-auth",
    "GET /api/v1/auth/legal-versions": "public read of the current Terms/Privacy versions, no data",
    "GET /api/v1/auth/verify-email": "email verification link, magic-token auth",
    "POST /api/v1/auth/verify-email/resend": "verification-link resend; pre-auth, enumeration-safe (same 200 always) + rate-limited",
    "POST /api/v1/auth/passkeys/login/begin": "passkey login challenge, pre-auth",
    "POST /api/v1/auth/passkeys/login/complete": "passkey login response, pre-auth",
    "POST /api/v1/auth/mfa/verify": "MFA challenge, pre-auth (token in body)",
    "POST /api/v1/auth/refresh": "rotates refresh-cookie; pre-auth by design",
    "POST /api/v1/auth/forgot-password": "reset-code request; pre-auth, enumeration-safe + rate-limited",
    "POST /api/v1/auth/reset-password": "reset-code redemption; pre-auth (code in body)",
    "POST /api/v1/auth/invites/preview": "team invite preview (QA D4-2); pre-auth, token in body, rate-limited",
    "POST /api/v1/auth/invites/accept": "team invite acceptance (QA D4-2); pre-auth account creation, token in body, rate-limited",
}

# Webhook callbacks from third parties / internal — these use payload
# signature verification or short-lived state tokens, NOT session auth.
_WEBHOOKS = {
    "POST /api/v1/billing/appsumo/webhooks": "Timestamp and body signature are verified before any event is applied",
    "POST /api/v1/webhooks/alertmanager": (
        "Alertmanager intake; dedicated write-only Bearer secret verified inline "
        "before body/database access, without user or internal-service authority"
    ),
    "POST /api/v1/billing/webhooks": "Stripe webhook; signature verified inline",
    "POST /api/v1/billing/paypal/webhooks": "PayPal webhook; signature verified with PayPal inline",
    "GET /api/v1/connectors/callback": "OAuth callback; state token verified inline",
    "POST /api/v1/connectors/salesforce/callback-requests/{tenant_id}/{token}": (
        "Salesforce -> Talky callback request; per-tenant webhook token verified inline"
    ),
    "POST /api/v1/connectors/salesforce/outbound-message/{tenant_id}/{token}": (
        "Salesforce Outbound Message (SOAP); per-tenant webhook token + org id verified inline"
    ),
    "POST /api/v1/webhooks/call/goal-achieved": "internal call hook; signature verified",
    "POST /api/v1/webhooks/call/mark-spam": "internal call hook; signature verified",
    "POST /api/v1/webhooks/secure/call/goal-achieved": "signature-verified webhook",
    "POST /api/v1/webhooks/secure/call/mark-spam": "signature-verified webhook",
    "POST /api/v1/webhooks/secure/idempotent-example": "signature-verified webhook",
    "POST /api/v1/webhooks/secure/admin/configure": "signature-verified webhook",
}

# Public endpoints — no tenant data exposed.
_PUBLIC = {
    "GET /api/v1/plans/": "public plan catalog (no per-tenant data)",
    "GET /api/v1/plans/payg": "public pay-as-you-go prices (no per-tenant data)",
    "GET /api/v1/plans/subscriber-bundles": "public subscriber bundle prices without account or order data",
    "GET /api/v1/billing/plans": "billing-module passthrough to the same public plan catalog (no per-tenant data)",
    "POST /api/v1/public/contact-enquiries": (
        "anonymous rate-limited, CSRF-checked enquiry intake; inserts platform-owned "
        "records and returns only its receipt, never tenant data"
    ),
    "GET /api/v1/support/attachments/{attachment_id}/content": (
        "local-storage support download; the HMAC-signed, 5-minute link minted only after "
        "the authenticated GET /support/attachments/{id} permission check is the capability"
    ),
}

KNOWN_PUBLIC_ROUTES: dict[str, str] = {
    **_AUTH_FLOWS, **_WEBHOOKS, **_PUBLIC,
}


# --- the audit -------------------------------------------------------


def _route_has_auth_dep(endpoint_func) -> bool:
    """True if the function (or any of its router-level dependencies)
    chains to ``get_current_user`` / ``require_admin`` / etc."""
    auth_dep_names = {
        "get_current_user", "require_admin", "get_optional_user",
        "verify_admin_token",
        # Higher-privilege guards that all chain to get_current_user.
        # Omitting these produced false-positive "leaks" on the
        # platform-admin-only user-management routes (they ARE secured).
        "require_platform_admin", "require_tenant_member",
        "require_permissions",
    }
    sig = inspect.signature(endpoint_func)
    src = inspect.getsource(endpoint_func)
    # Quick textual check on the source — covers Depends() calls
    # whether they're top-level params or nested in `dependencies=[...]`.
    if any(name in src for name in auth_dep_names):
        return True
    # Param-level check as a fallback.
    for param in sig.parameters.values():
        ann = str(param.annotation)
        if any(name in ann for name in auth_dep_names):
            return True
    return False


def _route_level_auth(route) -> bool:
    """True if the route carries an auth dependency at the ROUTER or decorator
    level (e.g. ``APIRouter(dependencies=[Depends(require_admin)])`` or
    ``@router.get(..., dependencies=[...])``). The handler-source scan above
    can't see these, but FastAPI merges them into ``route.dependant`` — so walk
    the resolved dependency tree and look for an auth callable. Router-level
    auth is a first-class, valid pattern; a route gated this way is NOT a leak.
    """
    auth_dep_names = {
        "get_current_user", "require_admin", "get_optional_user",
        "verify_admin_token", "require_platform_admin",
        "require_tenant_member", "require_permissions",
    }
    seen: set[int] = set()
    stack = list(getattr(getattr(route, "dependant", None), "dependencies", []) or [])
    while stack:
        dep = stack.pop()
        if id(dep) in seen:
            continue
        seen.add(id(dep))
        name = getattr(getattr(dep, "call", None), "__name__", "")
        if name in auth_dep_names:
            return True
        stack.extend(getattr(dep, "dependencies", []) or [])
    return False


def _route_has_db_dep(endpoint_func) -> bool:
    """True if the function takes a database dependency that triggers
    a per-request connection. These are the routes that need the RLS
    tenant context to be set."""
    db_dep_names = {
        "get_db_client", "get_db_read_client", "get_db_pool",
    }
    src = inspect.getsource(endpoint_func)
    return any(name in src for name in db_dep_names)


def _norm_route_key(method: str, path: str) -> str:
    return f"{method.upper()} {path}"


def _collect_api_routes(routes, prefix: str = ""):
    """Yield (full_path, APIRoute) for every route, recursing into
    included sub-routers.

    FastAPI's ``include_router`` used to flatten every sub-route into a
    top-level ``APIRoute`` on ``app.routes``. Newer FastAPI (0.128+)
    instead mounts each included router as an internal ``_IncludedRouter``
    whose real ``APIRoute`` objects live on ``original_router.routes``
    with the prefix carried on the mount's ``include_context``. A flat
    ``for route in app.routes`` therefore finds ZERO APIRoutes on the
    newer version and the audit silently passes.

    This walker reconstructs full paths across BOTH layouts so the
    safeguard keeps working regardless of the installed FastAPI version.
    """
    from fastapi.routing import APIRoute

    for route in routes:
        if isinstance(route, APIRoute):
            yield (prefix + route.path, route)
        elif type(route).__name__ == "_IncludedRouter":
            include_ctx = getattr(route, "include_context", None)
            sub_prefix = getattr(include_ctx, "prefix", "") or ""
            original = getattr(route, "original_router", None)
            if original is not None:
                yield from _collect_api_routes(
                    original.routes, prefix + sub_prefix,
                )
        elif hasattr(route, "routes"):
            # Plain Mount / sub-app — recurse without a known prefix.
            yield from _collect_api_routes(route.routes, prefix)


@pytest.mark.skipif(
    "main" not in __import__("sys").modules
    and not __import__("importlib").util.find_spec("app.main"),
    reason="app.main not importable in this test environment",
)
def test_every_db_route_requires_auth():
    """The systemic safeguard.

    Walks every FastAPI route registered on the live app. For each
    route that takes a DB dependency, asserts the handler also takes
    an auth dependency UNLESS the route is in the allowlist above.

    Failure mode: an endpoint touches a tenant-scoped table without
    triggering RLS context setup, returns 404/500 to legitimate
    users, and gets reported as "DB shows empty but data is there."
    """
    from app.main import app

    leaks: list[str] = []
    audited: int = 0

    for path, route in _collect_api_routes(app.routes):
        for method in route.methods:
            if method == "HEAD":  # auto-derived from GET
                continue
            audited += 1
            key = _norm_route_key(method, path)
            if key in KNOWN_PUBLIC_ROUTES:
                continue
            try:
                has_db = _route_has_db_dep(route.endpoint)
                has_auth = (
                    _route_has_auth_dep(route.endpoint)
                    or _route_level_auth(route)
                )
            except (OSError, TypeError):
                # Some endpoints (lambdas, builtins) don't have a
                # readable source. Skip — those are never tenant-scoped
                # in this codebase.
                continue
            if has_db and not has_auth:
                leaks.append(key)

    assert audited > 0, "Audit ran but found 0 routes — discovery is broken"
    assert not leaks, (
        "The following endpoints take a DB dependency but no auth "
        "dependency. Either add Depends(get_current_user) to the handler, "
        "or add the route to KNOWN_PUBLIC_ROUTES with a one-line reason:\n  "
        + "\n  ".join(sorted(leaks))
    )


def test_known_public_routes_actually_exist():
    """Catch typos / stale entries in the allowlist. If a route in
    KNOWN_PUBLIC_ROUTES no longer exists in the app, the entry is dead
    and should be removed — leaving it lets a future bug hide behind it.
    """
    from app.main import app

    real_routes: set[str] = set()
    for path, route in _collect_api_routes(app.routes):
        for method in route.methods:
            if method == "HEAD":
                continue
            real_routes.add(_norm_route_key(method, path))

    stale = [k for k in KNOWN_PUBLIC_ROUTES if k not in real_routes]
    assert not stale, (
        "KNOWN_PUBLIC_ROUTES has stale entries (remove or correct these):\n  "
        + "\n  ".join(sorted(stale))
    )


def test_appsumo_public_entry_points_do_not_authorize_a_workspace_or_staff_operation():
    from app.api.v1.dependencies import require_platform_admin
    from app.api.v1.endpoints import appsumo
    from app.main import app

    entry_points = {
        "GET /api/v1/auth/appsumo/offer": appsumo.current_offer,
        "GET /api/v1/auth/appsumo/redeem": appsumo.redeem,
        "GET /api/v1/auth/appsumo/callback": appsumo.callback,
        "POST /api/v1/auth/appsumo/logout": appsumo.partner_logout,
        "POST /api/v1/billing/appsumo/webhooks": appsumo.receive_event,
    }
    protected = {
        "GET /api/v1/billing/appsumo": appsumo.read_billing,
        "POST /api/v1/billing/appsumo/code": appsumo.change_billing,
        "POST /api/v1/billing/appsumo/claim": appsumo.change_billing,
        "POST /api/v1/billing/appsumo/resume": appsumo.change_billing,
        "GET /api/v1/admin/billing/appsumo/{tenant_id}": require_platform_admin,
        "POST /api/v1/admin/billing/appsumo/lookup": require_platform_admin,
    }
    # Partner input needs the full connection. Public terms and a saved balance do not.
    settings_guard = {
        "GET /api/v1/auth/appsumo/offer": appsumo.get_settings,
        "POST /api/v1/billing/appsumo/resume": appsumo.workspace_settings,
        "POST /api/v1/admin/billing/appsumo/lookup": appsumo.get_settings,
    }
    assert {k for k in KNOWN_PUBLIC_ROUTES if "/appsumo" in k} == set(entry_points)
    found = set()
    for path, route in _collect_api_routes(app.routes):
        if "/appsumo" not in path:
            continue
        for method in route.methods - {"HEAD"}:
            key = _norm_route_key(method, path)
            assert key not in found
            found.add(key)
            guards = [dep.call for dep in route.dependant.dependencies]
            if key in entry_points:
                assert route.endpoint is entry_points[key]
                assert settings_guard.get(key, appsumo.partner_settings) in guards
            else:
                assert key in protected and key not in KNOWN_PUBLIC_ROUTES
                assert _route_level_auth(route) and protected[key] in guards
                if method == "POST":
                    assert settings_guard.get(key, appsumo.partner_settings) in guards
    assert found == set(entry_points) | set(protected)


def test_contact_intake_exception_does_not_exempt_admin_read_or_update():
    """The public POST shares a module with private administration handlers."""
    from app.main import app

    expected = {
        "GET /api/v1/admin/contact-enquiries",
        "PATCH /api/v1/admin/contact-enquiries/{enquiry_id}",
    }
    found = set()
    for path, route in _collect_api_routes(app.routes):
        for method in route.methods:
            key = _norm_route_key(method, path)
            if key not in expected:
                continue
            found.add(key)
            assert key not in KNOWN_PUBLIC_ROUTES
            assert _route_has_db_dep(route.endpoint)
            assert _route_level_auth(route)
    assert found == expected


def test_alertmanager_exception_does_not_exempt_admin_incident_controls():
    """The dedicated integration credential grants one write-only POST route."""
    from app.main import app
    from app.api.v1.dependencies import require_platform_admin

    webhook_path = "/api/v1/webhooks/alertmanager"
    assert {
        key for key in KNOWN_PUBLIC_ROUTES
        if key.split(" ", 1)[1].startswith(webhook_path)
    } == {f"POST {webhook_path}"}
    assert not any(
        key.split(" ", 1)[1].startswith("/api/v1/admin/")
        for key in KNOWN_PUBLIC_ROUTES
    )
    expected = {
        "GET /api/v1/admin/incidents",
        "GET /api/v1/admin/incidents/{incident_id}",
        "POST /api/v1/admin/incidents/{incident_id}/acknowledge",
        "POST /api/v1/admin/incidents/{incident_id}/resolve",
        "GET /api/v1/admin/alerts/settings",
        "PUT /api/v1/admin/alerts/settings",
    }
    found = set()
    for path, route in _collect_api_routes(app.routes):
        for method in route.methods:
            key = _norm_route_key(method, path)
            if key not in expected:
                continue
            found.add(key)
            assert key not in KNOWN_PUBLIC_ROUTES
            assert _route_level_auth(route)
            # An ordinary user-auth guard would not preserve platform authority.
            stack = list(route.dependant.dependencies)
            seen = set()
            platform_guard_found = False
            while stack:
                dep = stack.pop()
                if id(dep) in seen:
                    continue
                seen.add(id(dep))
                if dep.call is require_platform_admin:
                    platform_guard_found = True
                stack.extend(dep.dependencies)
            assert platform_guard_found, f"Platform-admin guard missing: {key}"
    assert found == expected
