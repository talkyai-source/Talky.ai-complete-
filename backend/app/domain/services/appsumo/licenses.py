"""License lifecycle shared by the verified partner input and the signed-in buyer.

All writers require a service-scoped transaction. Store digests, never provider keys
or activation tickets. A partner event alone cannot choose a customer workspace.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable
from uuid import UUID

from app.domain.services import team_invites
from app.domain.services.billing_checkout import apply_plan_allocation
from app.domain.services.minutes_quota import compute_minutes_status
from app.domain.services.payg import PAYG_PLAN_ID
from app.domain.services.telephony.call_authority import read_formal_account_authority
from app.domain.services.topup_usage import record_topup_usage, topup_balance

from . import PAUSED_PLAN, PLAN_PREFIX, is_grant_plan
from .catalog import DealCatalog, DealTier, UnmappedPlan


class DealError(ValueError):
    """Only stable, public-safe codes may cross this boundary."""


def fingerprint(opaque: str) -> bytes:
    if not isinstance(opaque, str) or not opaque or len(opaque) > 1024:
        raise DealError("invalid_reference")
    return hashlib.sha256(opaque.encode("utf-8")).digest()


@dataclass(frozen=True, slots=True)
class Change:
    kind: str
    fingerprint: bytes
    event_ms: int
    purchased_at: datetime
    tier: int
    partner_plan_name: str | None
    previous: bytes | None = None
    refund: bool = False

    def __post_init__(self):
        if (self.kind not in {"purchase", "activate", "upgrade", "downgrade", "deactivate", "migrate"}
                or type(self.refund) is not bool or (self.refund and self.kind != "deactivate")
                or not isinstance(self.fingerprint, bytes) or len(self.fingerprint) != 32
                or type(self.event_ms) is not int or not 0 < self.event_ms < 2**63
                or self.purchased_at.utcoffset() is None or type(self.tier) is not int or self.tier < 1
                or (self.previous is not None and (not isinstance(self.previous, bytes) or len(self.previous) != 32))
                or (self.kind in {"upgrade", "downgrade", "migrate"}) != (self.previous is not None)):
            raise DealError("invalid_change")

    def receipt(self) -> bytes:
        return fingerprint(json.dumps([
            self.kind, self.fingerprint.hex(), self.previous.hex() if self.previous else None,
            self.event_ms, self.tier, self.partner_plan_name,
        ], ensure_ascii=False, separators=(",", ":")))


def _transaction(conn):
    if not conn.is_in_transaction():
        raise RuntimeError("Deal writes require a scoped transaction")


async def publish(conn, versions: Iterable[DealTier]) -> None:
    """Install approved versions atomically. A version cannot be edited, sold or reused."""
    _transaction(conn)
    versions = DealCatalog(versions).versions
    async with conn.transaction():
        for spec in sorted(versions, key=lambda item: item.version):
            installed = await conn.fetchval(
                "SELECT public.appsumo_publish($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
                spec.version, spec.partner_plan_name, spec.tier, spec.effective_from,
                spec.minutes, spec.agents, spec.users, spec.campaigns, spec.concurrent_calls, spec.allow_topups)
            if not installed:
                raise DealError("version_conflict")


async def read_grant(conn, tenant_id: UUID):
    """Return customer-facing terms only. No ticket or provider reference leaves storage."""
    row = await conn.fetchrow(
        """SELECT d.version,d.partner_plan_name,d.tier,d.minutes,d.agents,d.users,d.campaigns,
                  d.concurrent_calls,d.allow_topups,l.bound_at
             FROM appsumo_licenses l JOIN LATERAL public.appsumo_read_terms(l.version) d ON true
            WHERE l.tenant_id=$1::uuid AND l.state='active'""", tenant_id)
    return dict(row) if row else None


async def _terms(conn, change: Change) -> DealTier:
    record = await conn.fetchrow(
        "SELECT * FROM public.appsumo_offer_at($1,$2,$3)",
        change.partner_plan_name, change.tier, change.purchased_at)
    if not record:
        raise UnmappedPlan("No approved terms for this purchase")
    return DealTier(**dict(record))


async def _log(conn, receipt, license_id, kind, version, event_ms, result, *, refund=False, actor_id=None):
    await conn.execute("SELECT public.appsumo_record($1,$2,$3,$4,$5,$6,$7,$8)",
                       receipt, license_id, kind, version, event_ms, result, refund, actor_id)
    return result


async def _find(conn, ref):
    return await conn.fetchrow("SELECT * FROM public.appsumo_lock_reference($1)", ref)


async def apply_change(conn, change: Change) -> str:
    """Process one authenticated event. Retries and out-of-order old keys cannot regrant."""
    _transaction(conn)
    async with conn.transaction():
        for ref in sorted({change.fingerprint, change.previous or change.fingerprint}):
            await conn.execute("SELECT pg_advisory_xact_lock($1::bigint)", int.from_bytes(ref[:8], "big", signed=True))
        receipt = change.receipt()
        if await conn.fetchval("SELECT public.appsumo_seen($1)", receipt):
            return "duplicate"
        current = await _find(conn, change.previous or change.fingerprint)
        if current is None:
            if change.previous:
                raise DealError("missing_predecessor")
            spec = await _terms(conn, change)
            state = {"purchase": "inactive", "activate": "active", "deactivate": "deactivated"}[change.kind]
            license_id = await conn.fetchval(
                "SELECT public.appsumo_register($1,$2,$3,$4,$5)", spec.version, state,
                change.purchased_at, change.event_ms, change.fingerprint)
            return await _log(conn, receipt, license_id, change.kind, spec.version, change.event_ms, "applied", refund=change.refund)
        return await _update(conn, change, current, receipt)


async def _update(conn, change, current, receipt):
    license_id, version = current["id"], current["version"]
    if change.previous and current["state"] == "deactivated" and current["retired_at"] is None:
        # AppSumo ends the old key only after we accept its replacement. Accepting
        # one for an ended license would bill a tier the buyer never receives.
        raise DealError("ambiguous_order")
    if (change.kind == "deactivate" and change.event_ms < current["event_ms"]
            and current["retired_at"] is None and current["state"] != "deactivated"):
        # Filing this away as old would leave a refunded buyer with the plan.
        raise DealError("ambiguous_order")
    if (current["retired_at"] is not None or current["state"] == "deactivated"
            or change.event_ms < current["event_ms"]
            or change.kind == "purchase"
            or (change.kind == "activate" and current["state"] == "active")):
        return await _log(conn, receipt, license_id, change.kind, version, change.event_ms, "stale", refund=change.refund)
    # A lifetime upgrade rotates the key and can share the activation's millisecond.
    # A same-key subscription tier conflict needs reconciliation with the partner.
    if (change.event_ms == current["event_ms"] and change.kind in {"upgrade", "downgrade"}
            and change.fingerprint == change.previous):
        raise DealError("ambiguous_order")
    refunded = await _replacement_already_refunded(conn, change)
    state = "deactivated" if change.kind == "deactivate" or refunded else "active"
    if change.kind == "activate":
        spec = await conn.fetchrow("SELECT tier,partner_plan_name FROM public.appsumo_read_terms($1)", version)
        if (change.tier != spec["tier"] or
                (change.partner_plan_name is not None and spec["partner_plan_name"] != change.partner_plan_name)):
            raise DealError("tier_mismatch")
    if change.previous and not refunded:
        version = (await _terms(conn, change)).version
    if current["tenant_id"]:
        await _project_change(conn, current, state, version, receipt)
    if not await conn.fetchval(
            "SELECT public.appsumo_transition($1,$2,$3,$4,$5,$6,$7,$8)",
            license_id, current["tenant_id"], change.previous or change.fingerprint,
            change.previous if refunded else change.fingerprint, current["version"], state, version, change.event_ms):
        raise DealError("key_conflict")
    return await _log(conn, receipt, license_id, change.kind, version, change.event_ms, "applied", refund=change.refund)


async def _replacement_already_refunded(conn, change) -> bool:
    """We missed the tier change and the buyer refunded the new key meanwhile.

    The resent change is the only message that links the new key to the old one, so it
    ends the old license as well. Otherwise a refunded buyer would keep the old plan.
    """
    if change.previous in (None, change.fingerprint):
        return False
    new = await _find(conn, change.fingerprint)
    return (new is not None and new["state"] == "deactivated"
            and new["tenant_id"] is None and new["retired_at"] is None)


async def _project_change(conn, current, state, version, receipt):
    tenant_id = current["tenant_id"]
    tenant = await conn.fetchrow(
        "SELECT plan_id,stripe_subscription_id,minutes_allocated FROM tenants WHERE id=$1 FOR UPDATE", tenant_id)
    if not tenant or tenant["plan_id"] != PLAN_PREFIX + current["version"] or tenant["stripe_subscription_id"]:
        # A provider plan arriving later cannot be overwritten by an old deal event.
        if state == "deactivated":
            return
        raise DealError("plan_conflict")
    if state == "deactivated":
        await apply_plan_allocation(conn, str(tenant_id), 0)
        await conn.execute("UPDATE tenants SET plan_id=$2 WHERE id=$1", tenant_id, PAUSED_PLAN)
        await conn.execute(
            """UPDATE dialer_jobs SET status='blocked',last_error='license_revoked',updated_at=now()
               WHERE tenant_id=$1 AND status IN ('pending','retry_scheduled')""", tenant_id)
    elif current["version"] != version:
        tid = str(tenant_id)
        await record_topup_usage(conn, tid)
        # A tier change cannot turn minutes already covered by the old tier into
        # a paid debit. Keep the same window and carry the difference once.
        old = tenant["minutes_allocated"]
        new = await conn.fetchval("SELECT minutes FROM public.appsumo_read_terms($1)", version)
        consumed = (await compute_minutes_status(conn, tid)).require_available().used_minutes
        delta = max(0, consumed - new) - max(0, consumed - old)
        if delta < 0:
            delta = max(delta, -max(0, await topup_balance(conn, tid, old)))
        if delta:
            await conn.execute(
                """INSERT INTO billing_ledger(tenant_id,kind,minutes_delta,provider_event_id,note)
                   VALUES($1,'adjustment',$2,$3,'Preserve purchased minutes across a tier change')""",
                tenant_id, delta, "deal-tier:" + receipt.hex())
        await conn.execute(
            "UPDATE tenants SET plan_id=$2,minutes_allocated=$3 WHERE id=$1", tenant_id, PLAN_PREFIX + version, new)


async def issue_ticket(conn, ref: bytes, subject: str, tier: int, *, issued_at: int,
                       scope: str = "") -> str:
    """Exchange a verified ownership proof for a single-use browser ticket."""
    _transaction(conn)
    row = await _find(conn, ref)
    if not row or row["retired_at"] or row["state"] != "active":
        raise DealError("inactive_license")
    owner = fingerprint(subject)
    if row["buyer_digest"] is not None and row["buyer_digest"] != owner:
        raise DealError("already_bound")
    if type(tier) is not int or tier != await conn.fetchval(
            "SELECT tier FROM public.appsumo_read_terms($1)", row["version"]):
        raise DealError("tier_mismatch")
    ticket = secrets.token_urlsafe(32)
    if type(issued_at) is not int or not await conn.fetchval(
            "SELECT public.appsumo_issue_claim($1,$2,$3,$4)", fingerprint(scope + ticket), ref, owner, issued_at):
        raise DealError("invalid_ticket")
    return ticket


async def _lock_buyer(conn, tenant_id, user_id):
    tenant = await conn.fetchrow(
        """SELECT status,subscription_status,plan_id,stripe_subscription_id,minutes_allocated
           FROM tenants WHERE id=$1 FOR UPDATE""", tenant_id)
    verified = await conn.fetchval(
        """SELECT true FROM user_profiles u JOIN tenant_users m ON m.user_id=u.id
           JOIN roles r ON r.id=m.role_id
           WHERE u.id=$1 AND u.tenant_id=$2 AND u.is_active AND u.is_verified
             AND m.tenant_id=$2 AND m.status='active' AND r.name='tenant_admin'
           FOR SHARE OF u,m""", user_id, tenant_id)
    if not verified or not tenant:
        raise DealError("owner_required")
    authority = await read_formal_account_authority(conn, tenant_id)
    if not authority.allowed or tenant["status"] != "active" or tenant["subscription_status"] not in {"inactive", "active"}:
        raise DealError("account_unavailable")
    return tenant


async def _has_paid_plan(conn, tenant, tenant_id):
    if (tenant["plan_id"] not in {None, PAYG_PLAN_ID, PAUSED_PLAN} or tenant["stripe_subscription_id"]
            or tenant["minutes_allocated"] != 0):
        return True
    if await conn.fetchval(
            """SELECT true FROM subscriptions WHERE tenant_id=$1
               AND status NOT IN ('canceled','cancelled','incomplete_expired') LIMIT 1""", tenant_id):
        return True
    if await conn.fetchval(
            """SELECT true FROM paypal_subscriptions WHERE tenant_id=$1
               AND status IN ('creating','unknown','approval_pending','active','past_due','suspended') LIMIT 1""",
            tenant_id):
        return True
    return bool(await conn.fetchval(
        """SELECT true FROM billing_checkout_attempts WHERE tenant_id=$1
           AND status IN ('creating','ready','unknown') LIMIT 1""", tenant_id))


async def invited_emails(redis, tenant_id: UUID | str) -> set[str]:
    """Everyone with an open invitation; each holds one seat."""
    async with asyncio.timeout(2):
        pending = await team_invites.pending(redis, str(tenant_id), now=datetime.now(timezone.utc))
    return {invite.email for invite in pending}


async def require_invite_capacity(conn, redis, tenant_id: UUID | str, *, recipient: str | None = None) -> None:
    """Check open links under the same tenant lock used to admit new members.

    A replacement reuses its recipient's slot. The membership trigger still
    rechecks the hard cap when a token is accepted, including after a downgrade.
    """
    _transaction(conn)
    plan = await conn.fetchval("SELECT plan_id FROM tenants WHERE id=$1 FOR KEY SHARE", tenant_id)
    if not is_grant_plan(plan):
        return
    await conn.fetchval("SELECT id FROM tenants WHERE id=$1 FOR NO KEY UPDATE", tenant_id)
    grant = await read_grant(conn, tenant_id)
    if not grant or PLAN_PREFIX + grant["version"] != plan:
        raise DealError("deal_unavailable")
    if redis is None:
        raise RuntimeError("Cannot verify team invitations")
    recipients = await invited_emails(redis, tenant_id)
    if recipient is not None:
        recipients.add(recipient)
    await _require_seats(conn, tenant_id, grant["users"], len(recipients))


async def _require_seats(conn, tenant_id, seats, invitations=0):
    members = await conn.fetchval(
        "SELECT count(*) FROM tenant_users WHERE tenant_id=$1 AND status IN ('pending','active')", tenant_id)
    if members + invitations > seats:
        raise DealError("deal_users")


async def _require_capacity(conn, tenant_id, version):
    terms = await conn.fetchrow("SELECT * FROM public.appsumo_read_terms($1)", version)
    if not terms:
        raise DealError("deal_unavailable")
    await _require_seats(conn, tenant_id, terms["users"])
    counts = await conn.fetchrow(
        """SELECT count(*) AS campaigns, count(*) FILTER (WHERE status IN ('running','scheduled')) AS agents
             FROM campaigns WHERE tenant_id=$1 AND status<>'deleted'""", tenant_id)
    for field in ("campaigns", "agents"):
        if counts[field] > terms[field]:
            raise DealError("deal_" + field)
    if await conn.fetchval(
            """SELECT true FROM calls WHERE tenant_id=$1 AND is_test IS NOT TRUE AND (
                      (ended_at IS NULL AND duration_seconds IS NULL AND status NOT IN
                       ('ended','completed','failed','cancelled','canceled','rejected','busy','no_answer'))
                      OR billing_status IN ('reserved','held')) LIMIT 1""", tenant_id):
        raise DealError("deal_busy")
    return terms["minutes"]


async def claim(conn, ticket: str, tenant_id: UUID, user_id: UUID, *,
                expected_version: str | None = None, single_use: bool = False) -> str:
    """Bind once, only to the signed-in admin's confirmed workspace, never from a URL tenant ID."""
    _transaction(conn)
    async with conn.transaction():
        digest = fingerprint(ticket)
        pending = await conn.fetchrow("SELECT * FROM public.appsumo_lock_claim($1)", digest)
        if not pending:
            raise DealError("invalid_ticket")
        row = await _find(conn, pending["fingerprint"])
        if not row or row["state"] != "active" or row["retired_at"]:
            raise DealError("inactive_license")
        if expected_version is not None and row["version"] != expected_version:
            raise DealError("terms_changed")
        tenant = await _lock_buyer(conn, tenant_id, user_id)
        if single_use and row["tenant_id"]:
            raise DealError("invalid_code")
        if row["tenant_id"] and (row["tenant_id"] != tenant_id or row["buyer_digest"] != pending["buyer_digest"]):
            raise DealError("already_bound")
        if not await conn.fetchval("SELECT public.appsumo_take_claim($1)", digest):
            raise DealError("invalid_ticket")
        if row["tenant_id"] == tenant_id:
            return "unchanged"
        if await _has_paid_plan(conn, tenant, tenant_id):
            raise DealError("plan_conflict")
        minutes = await _require_capacity(conn, tenant_id, row["version"])
        await apply_plan_allocation(conn, str(tenant_id), minutes)
        await conn.execute("UPDATE tenants SET plan_id=$2 WHERE id=$1", tenant_id, PLAN_PREFIX + row["version"])
        if not await conn.fetchval("SELECT public.appsumo_bind($1,$2,$3,$4,$5)", row["id"],
                                   tenant_id, user_id, pending["buyer_digest"], row["version"]):
            raise DealError("already_bound")
        await _log(conn, fingerprint("bind:" + str(row["id"])), row["id"], "bind", row["version"],
                   row["event_ms"], "applied", actor_id=user_id)
        return "bound"


async def resume_prepaid(conn, tenant_id: UUID, user_id: UUID) -> str:
    """Allow future calls using only purchased minutes, after an explicit owner decision."""
    _transaction(conn)
    async with conn.transaction():
        grant = await conn.fetchrow(
            """SELECT id,version,paid_resumed_at FROM appsumo_licenses
               WHERE tenant_id=$1 AND state='deactivated' ORDER BY bound_at DESC,id DESC LIMIT 1 FOR UPDATE""",
            tenant_id)
        tenant = await _lock_buyer(conn, tenant_id, user_id)
        if not grant:
            raise DealError("no_paused_license")
        if grant["paid_resumed_at"] and tenant["plan_id"] == PAYG_PLAN_ID:
            return "unchanged"
        if tenant["plan_id"] != PAUSED_PLAN or await _has_paid_plan(conn, tenant, tenant_id):
            raise DealError("plan_conflict")
        if not await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM plans WHERE id=$1 AND billing_model='prepaid' AND minutes=0)",
                PAYG_PLAN_ID):
            raise DealError("prepaid_unavailable")
        await conn.execute("UPDATE tenants SET plan_id=$2 WHERE id=$1", tenant_id, PAYG_PLAN_ID)
        ms = await conn.fetchval(
            """UPDATE appsumo_licenses SET paid_resumed_at=clock_timestamp(),updated_at=clock_timestamp()
               WHERE id=$1 AND tenant_id=$2 AND state='deactivated' AND paid_resumed_at IS NULL
               RETURNING floor(extract(epoch FROM paid_resumed_at)*1000)::bigint""", grant["id"], tenant_id)
        if ms is None:
            raise DealError("plan_conflict")
        await _log(conn, fingerprint("resume:" + str(grant["id"])), grant["id"], "resume", grant["version"],
                   ms, "applied", actor_id=user_id)
        return "resumed"
