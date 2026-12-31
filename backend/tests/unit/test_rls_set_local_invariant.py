"""
Lock the RLS session-variable invariant permanently.

Postgres RLS here is driven by the GUCs ``app.current_tenant_id`` and
``app.bypass_rls``. There are two ways to set them and only one is safe:

    SET app.bypass_rls = 'on'                      -- SESSION scope. Unsafe.
    SELECT set_config('app.current_tenant_id',$1,false)  -- also session. Unsafe.

    SET LOCAL app.bypass_rls = 'on'                -- transaction scope. Safe.
    SELECT set_config('app.current_tenant_id',$1,true)   -- transaction scope. Safe.

Why session scope is unsafe here:

  * Under **PgBouncer transaction pooling** (the intended production topology --
    see ``infra/pgbouncer/pgbouncer.ini``) a bare ``SET`` runs in its own implicit
    transaction, lands on whichever server connection PgBouncer picks for it, and
    is then released. The *next* statement may be routed to a different server
    connection entirely -- so the GUC both fails to apply where it was meant to
    and pollutes a connection that other tenants will use.
  * asyncpg's own pool issues ``RESET ALL`` on release (``pool.py`` ->
    ``Connection.reset()``), so on the *native* pool session GUCs do not leak
    between borrowers. That is why this is currently latent rather than live --
    and precisely why it needs a test: the protection comes from a library
    implementation detail, not from this codebase, and it disappears the moment
    PgBouncer is introduced.

The canonical safe helper is ``app.core.db_utils.acquire_with_tenant``.

This test is modelled on ``test_no_domain_api_imports.py``: parse each file with
``ast`` rather than grepping raw text, so comments and docstrings cannot produce
false positives and reformatting cannot defeat the check.

See ``docs/v2/rls-set-audit.md`` (ticket TKT-009) for the full inventory.
"""

from __future__ import annotations

import ast
import re
import runpy
from pathlib import Path

import pytest

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_APP_ROOT = _BACKEND_ROOT / "app"

# A bare `SET app.<guc>` -- session scope. `SET LOCAL app.<guc>` is fine.
_SESSION_SET = re.compile(r"\bSET\s+(?!LOCAL\b)app\.", re.IGNORECASE)

# set_config('app.<guc>', <value>, false) -- the third argument is is_local.
_SESSION_SET_CONFIG = re.compile(
    r"set_config\s*\(\s*['\"]app\.[^'\"]+['\"]\s*,[^,]*,\s*false\s*\)",
    re.IGNORECASE,
)

# Known-unsafe sites, tracked as F-24 in docs/v2/09-known-issues.md.
#
# These are NOT approved. They are recorded here so the invariant can be enforced
# for all new code while the existing debt is paid down deliberately -- 42 call
# sites across 12 files, with real behaviour change, is not a drive-by edit.
#
# Remove an entry the moment its file is fixed. `test_allowlist_has_no_stale_entries`
# will fail if an entry stops being needed, so this list cannot silently rot into
# permanent permission.
_KNOWN_UNSAFE: dict[str, str] = {}


def _python_files() -> list[Path]:
    return sorted(p for p in _APP_ROOT.rglob("*.py") if p.is_file())


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """Ids of Constant nodes that are docstrings, so prose can't trip the check."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if not body:
                continue
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                if isinstance(first.value.value, str):
                    found.add(id(first.value))
    return found


def _session_scoped_rls_statements(source: str) -> list[str]:
    """Return every SQL string literal in `source` that sets an RLS GUC at session scope."""
    tree = ast.parse(source)
    skip = _docstring_nodes(tree)
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in skip:
            continue
        text = node.value
        if _SESSION_SET.search(text) or _SESSION_SET_CONFIG.search(text):
            hits.append(" ".join(text.split())[:120])
    return hits


@pytest.mark.parametrize(
    "path",
    _python_files(),
    ids=lambda p: str(p.relative_to(_APP_ROOT)).replace("\\", "/"),
)
def test_no_session_scoped_rls_set(path: Path) -> None:
    rel = str(path.relative_to(_APP_ROOT)).replace("\\", "/")
    hits = _session_scoped_rls_statements(path.read_text(encoding="utf-8"))

    if rel in _KNOWN_UNSAFE:
        assert hits, (
            f"{rel} is in the known-unsafe allowlist but no session-scoped RLS "
            f"statement was found. If it has been fixed, remove it from "
            f"_KNOWN_UNSAFE — see docs/v2/rls-set-audit.md."
        )
        return

    assert not hits, (
        f"{rel} sets an RLS session variable at SESSION scope: {hits}\n\n"
        f"Use `SET LOCAL` inside an explicit `async with conn.transaction():`, or "
        f"the canonical helper `app.core.db_utils.acquire_with_tenant(pool, tenant_id)`.\n"
        f"Session scope survives the statement and, under PgBouncer transaction "
        f"pooling, reaches other tenants' connections.\n"
        f"Background: docs/v2/rls-set-audit.md"
    )


def test_allowlist_has_no_stale_entries() -> None:
    """An allowlist entry that is no longer needed must be removed, not left to rot."""
    stale = []
    for rel in _KNOWN_UNSAFE:
        path = _APP_ROOT / rel
        if not path.exists():
            stale.append(f"{rel} (file no longer exists)")
            continue
        if not _session_scoped_rls_statements(path.read_text(encoding="utf-8")):
            stale.append(f"{rel} (fixed — delete this entry)")
    assert not stale, (
        "Stale _KNOWN_UNSAFE entries in test_rls_set_local_invariant.py: "
        f"{stale}. Remove them so the allowlist keeps meaning what it says."
    )


def test_canonical_helper_is_transaction_scoped() -> None:
    """The helper everything should migrate to must itself stay correct."""
    src = (_APP_ROOT / "core" / "db_utils.py").read_text(encoding="utf-8")
    assert "conn.transaction()" in src, (
        "acquire_with_tenant must open an explicit transaction — that is the whole "
        "reason it is the canonical helper."
    )
    assert not _session_scoped_rls_statements(
        src
    ), "acquire_with_tenant must not use session-scoped RLS statements."


# ---------------------------------------------------------------------------
# Invariant 2 (2026-08-30): a pooled connection with NO tenant context at all.
#
# Tonight production's app role lost its escape hatch:
#
#     ALTER ROLE talkyai NOSUPERUSER NOBYPASSRLS;
#
# (required — ``core/inbound_startup.py`` refuses to boot production inbound on
# a superuser role). Migration 0013 had already installed FORCE ROW LEVEL
# SECURITY plus one canonical policy per tenant-scoped table:
#
#     COALESCE(NULLIF(current_setting('app.bypass_rls', TRUE),'')::boolean, FALSE)
#     OR tenant_id = NULLIF(current_setting('app.current_tenant_id', TRUE),'')::uuid
#     [OR tenant_id IS NULL]
#
# ``current_setting(..., TRUE)`` yields NULL when the GUC was never set, so an
# UNSET GUC makes the whole expression FALSE. A ``pool.acquire()`` that sets
# neither GUC therefore matches ZERO ROWS — and reports success. The same
# expression is the WITH CHECK, so writes are silently rejected too. Proven on
# production 2026-08-30:
#
#     SELECT count(*) FROM calls  ->     0   with no GUC
#                                 ->  1041   with SET app.bypass_rls='true'
#
# This is a DIFFERENT failure from invariant 1 above. Invariant 1 is about
# setting the GUC at the WRONG SCOPE; this one is about not setting it AT ALL.
# A site that sets a GUC at session scope is therefore *not* reported here — it
# is already owned by ``test_no_session_scoped_rls_set``, and reporting it in
# both places would only make both allowlists lie.
#
# Scope discipline: a blanket ban on ``.acquire()`` would flag every Redis-ish
# and lock-ish acquisition in the tree and be deleted within a week. So a site
# is only reported when the enclosing function actually names an RLS-protected
# table in a SQL string it contains.
# ---------------------------------------------------------------------------

# Tables carrying the canonical 0013 policy.
#
# PROVENANCE: 0013 does NOT enumerate them — it discovers them dynamically
# ("every public table that has RLS enabled *and* a tenant_id column", see the
# DO block in Alembic/versions/0013_canonical_rls_policies.py), so there is no
# list in the migration to import. This constant is generated from the schema
# inventory and deliberately covers every RLS-protected table known to this
# repository. Adding a new policy/table requires adding it here in the same
# change; the inventory script independently discovers the schema set and its
# test below prevents drift.
_RLS_TABLES = (
    "abuse_detection_rules",
    "abuse_events",
    "action_plans",
    "admin_media_deletion_intents",
    "admin_media_deletion_request_keys",
    "ai_config_migrations",
    "appsumo_claims",
    "appsumo_events",
    "appsumo_license_refs",
    "appsumo_licenses",
    "appsumo_logout_receipts",
    "appsumo_oauth_states",
    "appsumo_signouts",
    "appsumo_tiers",
    "assistant_action_resolutions",
    "assistant_actions",
    "assistant_conversations",
    "audit_chain_state",
    "audit_event_types",
    "audit_logs",
    "billing_checkout_attempts",
    "billing_ledger",
    "billing_refund_snapshots",
    "billing_webhook_notifications",
    "billing_webhook_review_log",
    "call_events",
    "call_feedback",
    "call_guard_decisions",
    "call_lead_details",
    "call_legs",
    "call_velocity_snapshots",
    "call_workflows",
    "calls",
    "campaign_alert_outbox",
    "campaign_alert_state",
    "campaign_knowledge_nodes",
    "campaign_knowledge_sources",
    "campaign_lead_fields",
    "campaigns",
    "clients",
    "cloned_voices",
    "connector_accounts",
    "connectors",
    "contact_lists",
    "conversation_reviews",
    "conversations",
    "crm_deliveries",
    "dialer_jobs",
    "dnc_entries",
    "emergency_access_requests",
    "inbound_audit_events",
    "inbound_billing_hold_finalize_approvals",
    "inbound_campaign_configs",
    "inbound_did_assignments",
    "inbound_operation_idempotency",
    "inbound_reassignment_requests",
    "inbound_rejections",
    "inbound_usage_transactions",
    "incidents",
    "invoice_snapshots",
    "invoices",
    "leads",
    "legal_acceptances",
    "meetings",
    "paypal_plan_options",
    "paypal_subscription_payments",
    "paypal_subscriptions",
    "paypal_webhook_events",
    "paypal_webhook_review_log",
    "plan_price_options",
    "processed_webhook_events",
    "public_contact_enquiries",
    "rate_limit_events",
    "recordings",
    "recordings_s3",
    "refresh_tokens",
    "reminders",
    "review_reward_ledger",
    "secret_access_log",
    "security_events",
    "stream_events",
    "subscriptions",
    "supplier_charge_statements",
    "supplier_statement_evidence",
    "supplier_statement_reviews",
    "support_conversation_messages",
    "support_conversations",
    "support_kb_articles",
    "support_request_receipts",
    "support_ticket_attachments",
    "support_ticket_events",
    "support_ticket_messages",
    "support_ticket_reads",
    "support_tickets",
    "suspension_propagation_queue",
    "telephony_number_request_documents",
    "telephony_number_requests",
    "tenant_ai_configs",
    "tenant_ai_credentials",
    "tenant_alert_state",
    "tenant_call_limits",
    "tenant_codec_policies",
    "tenant_inbound_controls",
    "tenant_phone_numbers",
    "tenant_policy_audit_log",
    "tenant_provider_cost_events",
    "tenant_quota_usage",
    "tenant_quotas",
    "tenant_recording_policy",
    "tenant_route_policies",
    "tenant_runtime_policy_events",
    "tenant_runtime_policy_versions",
    "tenant_secrets",
    "tenant_settings",
    "tenant_sip_trunks",
    "tenant_sip_trust_policies",
    "tenant_supplier_charges",
    "tenant_telephony_concurrency_events",
    "tenant_telephony_concurrency_leases",
    "tenant_telephony_concurrency_policies",
    "tenant_telephony_credentials",
    "tenant_telephony_idempotency",
    "tenant_telephony_quota_events",
    "tenant_telephony_threshold_policies",
    "tenant_users",
    "topup_orders",
    "transcripts",
    "usage_records",
    "user_permissions",
    "user_profiles",
    "webhook_configs",
    "webhook_deliveries",
    "webhook_endpoints",
    "white_label_partners",
    "worker_status",
)


def test_rls_table_guard_matches_schema_inventory() -> None:
    """A migration cannot add protected surface without extending this guard."""
    inventory = runpy.run_path(str(_BACKEND_ROOT / "scripts" / "rls_acquire_inventory.py"))
    discovered, _tenant_scoped = inventory["discover_rls_tables"](_BACKEND_ROOT)
    assert tuple(sorted(set(_RLS_TABLES))) == _RLS_TABLES, (
        "_RLS_TABLES must remain sorted and duplicate-free so stale entries are "
        "reviewable instead of hidden in a generated-looking list"
    )
    assert set(_RLS_TABLES) == discovered, (
        "RLS table guard drifted from the schema inventory. "
        f"missing={sorted(discovered - set(_RLS_TABLES))}, "
        f"stale={sorted(set(_RLS_TABLES) - discovered)}"
    )


# A table named in a real SQL position, not in prose. `calls` is an ordinary
# English word ("the dialer calls the guard"), so an unanchored word match
# reports half the codebase.
_SQL_TABLE_REF = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+(?:ONLY\s+)?(?:public\.)?"
    r"(" + "|".join(_RLS_TABLES) + r")\b",
    re.IGNORECASE,
)

# Helpers that keep an RLS context alive for the complete connection use. A
# transaction-local SET performed before a bare acquire cannot count: its
# statement transaction ends before the protected query runs.
_CONTEXT_HELPERS = (
    "acquire_with_tenant",  # core/db_utils.py — the canonical helper
    "set_tenant_context_in_db",  # core/security/tenant_isolation.py
    "tenant_context(",  # core/security/tenant_isolation.py
    "_apply_rls_context",  # core/db.py
)

# Any scope: this test only asks whether a context is established at all.
_ANY_GUC_SET = re.compile(
    r"\bSET\s+(?:LOCAL\s+)?app\.(?:current_tenant_id|bypass_rls)\b", re.IGNORECASE
)
_ANY_SET_CONFIG = re.compile(r"set_config\s*\(\s*['\"]app\.", re.IGNORECASE)


# Only individually reviewed platform request operations may omit a GUC.
# The guards below pin every exception to its sole non-tenant table, schema
# and current platform-only permission admission. This is not tenant debt.
_KNOWN_NO_GUC: dict[str, str] = {
    "core/security/emergency_access.py::EmergencyAccess.approve": (
        "Platform recovery approver reads one request UUID and records distinct approvals/expiry, "
        "reads/updates the approver's own user_mfa row (TOTP proof), and records a refused code in "
        "login_attempts (the sign-in lockout counter) under the signed-in approver's own e-mail; "
        "emergency:approve admits platform admins today. The request table is tenantless."
    ),
    "core/security/emergency_access.py::EmergencyAccess.complete_review": (
        "Platform emergency admin records reviewer identity and notes on one request UUID after an incident; "
        "the reviewer may differ from its requestor. No tenant business table is queried."
    ),
    "core/security/emergency_access.py::EmergencyAccess.create_session": (
        "Platform session issuance reads/updates one approved, unexpired, unused request UUID; "
        "the HTTP caller first verifies authenticated requestor ownership. The object has no tenant_id."
    ),
    "core/security/emergency_access.py::EmergencyAccess.deny": (
        "Platform emergency approver denies one request UUID and records the denier identity; "
        "cross-operator denial is intentional, and only the tenantless recovery request is changed."
    ),
    "core/security/emergency_access.py::EmergencyAccess.get_pending_requests": (
        "Platform emergency admin intentionally lists pending, unexpired recovery requests across operators; "
        "tenant filtering would hide incidents, and this queue contains no tenant-owned business rows."
    ),
    "core/security/emergency_access.py::EmergencyAccess.get_request": (
        "Platform request UUID lookup supports session-owner verification and details restricted to "
        "requestor/recorded approver/admin; its sole table has no tenant_id or RLS policy."
    ),
    "core/security/emergency_access.py::EmergencyAccess.log_action": (
        "Internal currently unmounted helper appends an action to one platform request UUID; "
        "no application caller was found. Future integration needs a validated session/request boundary."
    ),
    "core/security/emergency_access.py::EmergencyAccess.request": (
        "Creates one platform break-glass request for the authenticated emergency requestor; "
        "requestor identity is the domain boundary. No tenant column or tenant business table is involved."
    ),
    "core/security/emergency_access.py::EmergencyAccess.terminate_session": (
        "Platform emergency operator revokes one recovery request/session and records its terminator; "
        "deliberate cross-requestor revocation touches only the tenantless platform request table."
    ),
    "core/security/emergency_access.py::EmergencyAccess.validate_session": (
        "Resolves a platform capability by token SHA-256, used status, expiry and unterminated state before "
        "tenant context exists; currently no application caller. This is not a tenant-data or UUID-only lookup."
    ),
}


def _acquisitions_without_tenant_context(path: Path) -> list[tuple[str, int, list[str]]]:
    """Report raw/bounded acquisition sites that establish no RLS context.

    Returns ``(qualified_function, lineno, tables)`` for every
    ``async with <expr>.acquire(...)`` or ``acquire_connection(...)`` where:

      * the enclosing function -- or any function enclosing *that* one, since a
        closure inherits the context its owner opened -- neither calls a helper
        from ``_CONTEXT_HELPERS`` nor emits a ``SET``/``set_config`` for an
        ``app.*`` GUC, and
      * the innermost enclosing function names an RLS-protected table in a SQL
        string literal.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    findings: list[tuple[str, int, list[str]]] = []

    def string_literals(node: ast.AST) -> str:
        return "\n".join(
            n.value
            for n in ast.walk(node)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        )

    def establishes_context(fn: ast.AST) -> bool:
        segment = ast.get_source_segment(source, fn) or ""
        if any(helper in segment for helper in _CONTEXT_HELPERS):
            return True
        literals = string_literals(fn)
        return bool(_ANY_GUC_SET.search(literals) or _ANY_SET_CONFIG.search(literals))

    def walk(node: ast.AST, names: list[str], functions: list[ast.AST]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, names + [child.name], functions + [child])
                continue
            if isinstance(child, ast.ClassDef):
                walk(child, names + [child.name], functions)
                continue
            if isinstance(child, ast.AsyncWith) and functions:
                for item in child.items:
                    call = item.context_expr
                    if (
                        isinstance(call, ast.Call)
                        and (
                            isinstance(call.func, ast.Attribute)
                            and call.func.attr in {"acquire", "acquire_connection"}
                            or isinstance(call.func, ast.Name)
                            and call.func.id == "acquire_connection"
                        )
                    ):
                        if any(establishes_context(fn) for fn in functions):
                            continue
                        tables = sorted(
                            {
                                m.lower()
                                for m in _SQL_TABLE_REF.findall(string_literals(functions[-1]))
                            }
                        )
                        if tables:
                            findings.append((".".join(names), child.lineno, tables))
            walk(child, names, functions)

    walk(tree, [], [])
    return findings


@pytest.mark.parametrize(
    "path",
    _python_files(),
    ids=lambda p: str(p.relative_to(_APP_ROOT)).replace("\\", "/"),
)
def test_pooled_acquire_establishes_tenant_context(path: Path) -> None:
    rel = str(path.relative_to(_APP_ROOT)).replace("\\", "/")
    offenders = [
        (fn, lineno, tables)
        for fn, lineno, tables in _acquisitions_without_tenant_context(path)
        if f"{rel}::{fn}" not in _KNOWN_NO_GUC
    ]

    assert not offenders, "\n".join(
        [
            "Pooled connection acquired with NO RLS tenant context:",
            *(
                f"  {rel}:{lineno}  {fn}()  queries: {', '.join(tables)}"
                for fn, lineno, tables in offenders
            ),
            "",
            "Production's app role has been NOSUPERUSER NOBYPASSRLS since 2026-08-30,",
            "and migration 0013 FORCEs a policy that evaluates FALSE when the GUC is",
            "unset. This connection therefore reads ZERO ROWS from those tables and",
            "reports success; writes are rejected by the same expression as WITH CHECK.",
            "",
            "Use the canonical helper (app/core/db_utils.py):",
            "    from app.core.db_utils import acquire_with_tenant",
            "    async with acquire_with_tenant(pool, tenant_id) as conn:   # tenant-scoped",
            "    async with acquire_with_tenant(pool, None) as conn:        # platform-wide",
            "",
            "Pass None ONLY where the tenant genuinely is not known yet, with a comment",
            "saying why that site is a platform responsibility — never just to avoid",
            "plumbing the tenant id through.",
        ]
    )


def test_incident_queries_require_an_rls_context(tmp_path: Path) -> None:
    """Platform-owned incidents are protected even though they lack tenant_id."""
    path = tmp_path / "unsafe_incident_reader.py"
    path.write_text(
        "async def read_incidents(pool):\n"
        "    async with pool.acquire() as conn:\n"
        "        return await conn.fetch('SELECT * FROM incidents')\n",
        encoding="utf-8",
    )
    assert _acquisitions_without_tenant_context(path) == [
        ("read_incidents", 2, ["incidents"])
    ]


@pytest.mark.parametrize("acquire", ["acquire_connection", "db_utils.acquire_connection"])
def test_bounded_acquire_without_tenant_context_is_rejected(tmp_path: Path, acquire: str) -> None:
    path = tmp_path / "unsafe_bounded_reader.py"
    path.write_text(
        "async def read_calls(pool):\n"
        f"    async with {acquire}(pool) as conn:\n"
        "        return await conn.fetch('SELECT * FROM calls')\n",
        encoding="utf-8",
    )
    assert _acquisitions_without_tenant_context(path) == [
        ("read_calls", 2, ["calls"])
    ]


def test_no_guc_allowlist_has_no_stale_entries() -> None:
    """An entry whose site no longer offends must be deleted, not left to rot."""
    stale: list[str] = []
    for key in _KNOWN_NO_GUC:
        rel, _, qualname = key.partition("::")
        path = _APP_ROOT / rel
        if not path.exists():
            stale.append(f"{key} (file no longer exists)")
            continue
        offending = {fn for fn, _lineno, _tables in _acquisitions_without_tenant_context(path)}
        if qualname not in offending:
            stale.append(f"{key} (fixed — delete this entry)")
    assert not stale, (
        "Stale _KNOWN_NO_GUC entries in test_rls_set_local_invariant.py: "
        f"{stale}. Remove them so the allowlist keeps meaning what it says."
    )


def _assert_platform_emergency_guc_scope(findings) -> None:
    expected = {
        "EmergencyAccess.approve", "EmergencyAccess.complete_review", "EmergencyAccess.create_session",
        "EmergencyAccess.deny", "EmergencyAccess.get_pending_requests", "EmergencyAccess.get_request",
        "EmergencyAccess.log_action", "EmergencyAccess.request", "EmergencyAccess.terminate_session",
        "EmergencyAccess.validate_session",
    }
    assert set(_KNOWN_NO_GUC) == {f"core/security/emergency_access.py::{fn}" for fn in expected}, (
        "Every no-GUC exception needs a separate scope/admission review; do not add a generic waiver"
    )
    assert len(findings) == len(expected) and {fn for fn, _line, _tables in findings} == expected
    for fn, _line, tables in findings:
        assert set(tables) == {"emergency_access_requests"}, (
            f"{fn} may omit a GUC only for emergency_access_requests; found {tables}"
        )
        assert len(_KNOWN_NO_GUC[f"core/security/emergency_access.py::{fn}"]) > 80


def test_platform_emergency_guc_exceptions_touch_only_the_reviewed_table() -> None:
    path = _APP_ROOT / "core/security/emergency_access.py"
    _assert_platform_emergency_guc_scope(_acquisitions_without_tenant_context(path))


def test_platform_emergency_exception_cannot_hide_a_new_tenant_query(tmp_path: Path) -> None:
    source = (_APP_ROOT / "core/security/emergency_access.py").read_text(encoding="utf-8")
    anchor = "        async with self.db_pool.acquire() as conn:\n"
    assert anchor in source
    path = tmp_path / "emergency_with_tenant_query.py"
    path.write_text(source.replace(anchor, anchor + "            await conn.fetch('SELECT * FROM calls')\n", 1),
                    encoding="utf-8")
    with pytest.raises(AssertionError, match="only for emergency_access_requests"):
        _assert_platform_emergency_guc_scope(_acquisitions_without_tenant_context(path))


def test_platform_emergency_exception_schema_still_has_no_tenant_or_rls_policy() -> None:
    migration = ast.parse((_BACKEND_ROOT / "Alembic/versions/0087_bootstrap_manual_parity.py").read_text(encoding="utf-8"))
    table, = [node for node in ast.walk(migration) if isinstance(node, ast.Call)
              and isinstance(node.func, ast.Name) and node.func.id == "_table" and node.args
              and isinstance(node.args[0], ast.Constant) and node.args[0].value == "emergency_access_requests"]
    body = ast.literal_eval(table.args[1])
    assert not re.search(r"\btenant_id\b", body, re.IGNORECASE)
    assert all(keyword.arg != "tenant" or ast.literal_eval(keyword.value) is False for keyword in table.keywords)
    helper, = [node for node in migration.body if isinstance(node, ast.FunctionDef) and node.name == "_table"]
    defaults = dict(zip((arg.arg for arg in helper.args.kwonlyargs), helper.args.kw_defaults))
    assert ast.literal_eval(defaults["tenant"]) is False
    security, = [node.value for node in helper.body if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == "security" for target in node.targets)]
    assert isinstance(security, ast.IfExp) and isinstance(security.test, ast.Name) and security.test.id == "tenant"
    platform_branch = "".join(node.value for node in ast.walk(security.orelse)
                              if isinstance(node, ast.Constant) and isinstance(node.value, str))
    assert "relrowsecurity OR relforcerowsecurity" in platform_branch and "pg_policy" in platform_branch
    assert "RAISE EXCEPTION '0087 refuses unknown platform security on " in platform_branch
    for relative in ("database/fresh_schema.sql", "database/schema/baseline_2026-06-02.sql"):
        schema = (_BACKEND_ROOT / relative).read_text(encoding="utf-8")
        declaration = re.search(r"CREATE TABLE public\.emergency_access_requests \((.*?)\n\);", schema, re.DOTALL)
        assert declaration and not re.search(r"\btenant_id\b", declaration.group(1), re.IGNORECASE)
    inventory = runpy.run_path(str(_BACKEND_ROOT / "scripts/rls_acquire_inventory.py"))
    _protected, tenant_scoped = inventory["discover_rls_tables"](_BACKEND_ROOT)
    assert "emergency_access_requests" not in tenant_scoped
    assert "emergency_access_requests" in _RLS_TABLES, "Keep the conservative inventory; do not drop table coverage"


def test_platform_emergency_exception_permission_admission_remains_narrow() -> None:
    """Source guard for the concrete current boundary; no application imports."""
    endpoint = ast.parse((_APP_ROOT / "api/v1/endpoints/emergency_access.py").read_text(encoding="utf-8"))
    expected = {
        "request_emergency_access": ["emergency:request"],
        "approve_emergency_request": ["emergency:approve"],
        "deny_emergency_request": ["emergency:approve"],
        "create_emergency_session": ["emergency:request"],
        "terminate_emergency_session": ["emergency:request", "emergency:admin"],
        "list_emergency_requests": ["emergency:admin"],
        "get_emergency_request": ["emergency:read"],
        "complete_emergency_review": ["emergency:admin"],
    }
    routes = [node for node in endpoint.body if isinstance(node, ast.AsyncFunctionDef) and node.decorator_list]
    # The one action a session opens admits the platform-admin role itself, whatever permissions exist.
    role_only = {"reset_colleague_second_step"}
    assert {node.name for node in routes} == set(expected) | role_only
    for route in routes:
        defaults = dict(zip((arg.arg for arg in route.args.args[-len(route.args.defaults):]), route.args.defaults))
        gate = "require_platform_admin" if route.name in role_only else f"require_permissions({expected[route.name]!r})"
        reviewed = ast.parse(f"Depends({gate})", mode="eval").body
        assert ast.dump(defaults["current_user"]) == ast.dump(reviewed)
    rbac = ast.parse((_APP_ROOT / "core/security/rbac.py").read_text(encoding="utf-8"))
    permission, = [node for node in rbac.body if isinstance(node, ast.ClassDef) and node.name == "Permission"]
    values = {node.value.value for node in permission.body if isinstance(node, ast.Assign)
              and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)}
    required = {value for permissions in expected.values() for value in permissions}
    assert required.isdisjoint(values), "New non-platform emergency grants need a new ownership/admission review"
    loader, = [node for node in rbac.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "get_user_permissions"]
    additions = [node for node in ast.walk(loader) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                 and isinstance(node.func.value, ast.Name) and node.func.value.id == "permissions"
                 and node.func.attr in {"add", "update"}]
    reviewed_add = ast.parse('permissions.add(Permission(row["name"]))', mode="eval").body
    assert len(additions) == 2 and all(ast.dump(node) == ast.dump(reviewed_add) for node in additions)
    dependencies = ast.parse((_APP_ROOT / "api/v1/dependencies.py").read_text(encoding="utf-8"))
    factory, = [node for node in dependencies.body if isinstance(node, ast.FunctionDef) and node.name == "require_permissions"]
    check, = [node for node in factory.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_check_permissions"]
    platform = ast.parse("if user_role == UserRole.PLATFORM_ADMIN:\n    return current_user").body[0]
    assert any(ast.dump(node) == ast.dump(platform) for node in check.body)
    rejection_test = ast.parse("not any(perm in user_perms for perm in required_perms)", mode="eval").body
    rejection, = [node for node in check.body if isinstance(node, ast.If)
                  and ast.dump(node.test) == ast.dump(rejection_test)]
    error, = rejection.body
    assert isinstance(error, ast.Raise) and isinstance(error.exc, ast.Call)
    assert isinstance(error.exc.func, ast.Name) and error.exc.func.id == "HTTPException"
    status_code, = [keyword.value for keyword in error.exc.keywords if keyword.arg == "status_code"]
    assert ast.dump(status_code) == ast.dump(ast.parse("status.HTTP_403_FORBIDDEN", mode="eval").body)
