"""Count or send privacy notice emails for one policy version.

From backend/, run python scripts/send_privacy_notice_email.py --help for options.
Dry runs read a snapshot. A send uses a dedicated database session for the
duration of the run, including pauses. A failed or interrupted attempt may
have reached the mailbox. Retrying it requires an explicit --retry-failed.
"""
from __future__ import annotations

import argparse
import asyncio
import math
import os
import re
import sys
from collections import Counter
from datetime import date
from email.errors import HeaderParseError, NonASCIILocalPartDefect
from email.policy import default as mail_policy
from html import escape
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from uuid import UUID

from asyncpg.exceptions import LockNotAvailableError

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# Read every profile, including ineligible people and prior outcomes. Otherwise
# an alias could receive a second copy when its original owner leaves the selection.
PROFILE_SQL = """
    SELECT up.id AS user_id, up.email, lower(btrim(up.email)) AS address_key,
           up.is_active, (up.is_verified AND up.email_verified_at IS NOT NULL) AS verified,
           (tu.user_id IS NOT NULL AND t.id IS NOT NULL) AS active_membership,
           up.role, r.name AS membership_role,
           (t.white_label_partner_id IS NOT NULL OR t.partner_id IS NOT NULL) AS partner_customer,
           (t.status <> 'active') AS account_inactive, ledger.outcome
    FROM public.user_profiles AS up
    {join} public.tenants AS t ON t.id = up.tenant_id
    {join} public.tenant_users AS tu
           ON tu.user_id = up.id AND tu.tenant_id = up.tenant_id AND tu.status = 'active'
    {join} public.roles AS r ON r.id = tu.role_id
    LEFT JOIN public.privacy_notice_emails AS ledger
           ON ledger.user_id = up.id AND ledger.policy_version = $1
"""
RECIPIENT_SQL = PROFILE_SQL.format(join="LEFT JOIN") + " ORDER BY address_key, up.created_at, up.id"
CURRENT_RECIPIENT_SQL = PROFILE_SQL.format(join="JOIN") + " WHERE up.id = $2 FOR SHARE OF up, t, tu, r"
LOCK_KEY = "hashtextextended('privacy_notice_emails:' || $1::text, 0)"
LOCK_SQL = f"SELECT pg_try_advisory_lock({LOCK_KEY})"
UNLOCK_SQL = f"SELECT pg_advisory_unlock({LOCK_KEY})"
CLAIM_SQL = """
    INSERT INTO public.privacy_notice_emails AS ledger (user_id, policy_version, outcome)
    VALUES ($1, $2, 'failed')
    ON CONFLICT (user_id, policy_version) DO UPDATE SET updated_at = now()
    WHERE ledger.outcome = 'failed' AND $3::boolean
    RETURNING user_id
"""
# The claim must not wait for ever behind another lock (seconds, connection and lock).
COMMAND_TIMEOUT = 30
LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '5s'"
MAX_LINE_BYTES = 900
LINE_TOO_LONG = "a line of the message is too long: break long paragraphs into shorter lines"
SENDER_NOT_READY = "the mail settings are not complete: nobody was contacted and nothing was recorded"
SENT_SQL = """
    UPDATE public.privacy_notice_emails SET outcome = 'sent', sent_at = now(), updated_at = now()
    WHERE user_id = $1 AND policy_version = $2 AND outcome = 'failed'
"""
DUPLICATE_SQL = """
    INSERT INTO public.privacy_notice_emails (user_id, policy_version, outcome)
    VALUES ($1, $2, 'skipped') ON CONFLICT (user_id, policy_version) DO NOTHING
"""


class NoticeParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes rejected arguments, which may contain private data.
        note = f" {LINE_TOO_LONG}." if message == "line too long" else ""
        self.exit(2, f"Invalid privacy notice arguments or message files.{note} See --help.\n")


def parse_args(argv=None):
    parser = NoticeParser(description=__doc__, allow_abbrev=False,
                          formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true", help="Deliver the approved subject and body.")
    mode.add_argument("--dry-run", action="store_true", help="Report counts only (the default).")
    parser.add_argument("--policy-version", required=True, help="Policy version in YYYY-MM-DD format.")
    parser.add_argument("--subject-file", type=Path, help="UTF-8 file containing one approved subject line.")
    parser.add_argument("--body-file", type=Path, help="UTF-8 file containing the approved plain text; no line may exceed 900 bytes.")
    parser.add_argument("--only-user", type=UUID, help="Limit this run to one user ID.")
    parser.add_argument("--recipients", choices=("all-verified", "account-admins"), default="all-verified")
    parser.add_argument("--exclude-partner-users", action="store_true", help="Exclude partner customer accounts.")
    parser.add_argument("--allow-empty", action="store_true", help="Accept a directory read of zero rows.")
    parser.add_argument("--retry-failed", action="store_true", help="Retry previously unconfirmed attempts; delivery may repeat.")
    parser.add_argument("--batch-size", type=int, default=10, help="Attempts between pauses.")
    parser.add_argument("--pause-seconds", type=float, default=60, help="Seconds to pause between batches.")
    parser.add_argument("--max-per-run", type=int, default=100, help="Maximum delivery attempts.")
    parser.add_argument("--max-consecutive-failures", type=int, default=3, help="Stop after this many consecutive failures.")
    options = parser.parse_args(argv)
    try:
        if date.fromisoformat(options.policy_version).isoformat() != options.policy_version:
            parser.error("policy version")
        if min(options.batch_size, options.max_per_run, options.max_consecutive_failures) < 1:
            parser.error("limits")
        if options.pause_seconds < 0 or not math.isfinite(options.pause_seconds):
            parser.error("pause")
        if options.send:
            if not options.subject_file or not options.body_file:
                parser.error("message files")
            subject = options.subject_file.read_bytes().decode("utf-8-sig")
            options.subject = re.sub(r"(?:\r\n|\r|\n)\Z", "", subject)
            options.body = options.body_file.read_bytes().decode("utf-8-sig")
            if not options.subject.strip() or "\r" in options.subject or "\n" in options.subject or not options.body.strip():
                parser.error("message content")
            # The plain part is sent as written, so a long line is refused, not wrapped.
            # Mail lines end at CR or LF only (str.splitlines would also split at a form feed).
            if any(len(line.encode()) > MAX_LINE_BYTES for line in re.split(r"\r\n|\r|\n", options.body)) or any(
                    len(line.encode()) > MAX_LINE_BYTES for line in html_part(options.body).split("\n")):
                parser.error("line too long")
    except (OSError, ValueError):
        parser.error("invalid date or unreadable message")
    return options


def html_part(body: str) -> str:
    """One <p> per paragraph; single line breaks become <br>; no line over 900 bytes."""
    budget = MAX_LINE_BYTES - 20  # room for <p>, </p> and <br>
    paragraphs = []
    for paragraph in body.replace("\r\n", "\n").replace("\r", "\n").split("\n\n"):
        lines = []
        for source_line in paragraph.split("\n"):
            pieces, current = [], None
            for word in escape(source_line).split(" "):
                if current is not None and len((current + " " + word).encode()) > budget:
                    pieces.append(current)
                    current = word
                else:
                    current = word if current is None else current + " " + word
            pieces.append(current)
            lines.append("\n".join(pieces))
        paragraphs.append("<p>" + "<br>\n".join(lines) + "</p>")
    return "\n".join(paragraphs)


def single_mailbox(value: str) -> bool:
    value = value.strip(" ")
    if not value or not value.isprintable():
        return False
    try:
        header = mail_policy.header_factory("To", value)
        if len(header.addresses) != 1 or any(not isinstance(d, NonASCIILocalPartDefect) for d in header.defects):
            return False
        mailbox = header.addresses[0]
    except (ValueError, HeaderParseError):
        return False
    return bool(not mailbox.display_name and mailbox.username and mailbox.domain and mailbox.addr_spec == value)


def exclusion(row, options):
    if options.only_user and row["user_id"] != options.only_user:
        return "outside selection"
    if not row["is_active"]:
        return "inactive"
    if not row["verified"]:
        return "unverified"
    if not single_mailbox(row["email"]):
        return "invalid address"
    if "platform_admin" in (row["role"], row["membership_role"]):
        return "platform staff"
    if not row["active_membership"]:
        return "no active membership"
    if options.exclude_partner_users and row["partner_customer"]:
        return "partner customer"
    if options.recipients == "account-admins" and row["membership_role"] not in ("tenant_admin", "partner_admin"):
        return "not account admin"
    return None


def plan_recipients(rows, options, counts, reasons=None):
    candidates, prior_duplicates = [], []
    for _, group in groupby(rows, key=itemgetter("address_key")):
        members = [(row, exclusion(row, options)) for row in group]
        # The ledger takes precedence over today's eligibility and --only-user.
        prior_claim = next((r for r, _ in members if r["outcome"] == "sent"), None)
        if prior_claim is None:
            prior_claim = next((r for r, _ in members if r["outcome"] == "failed"), None)
        winner = prior_claim
        if winner is None and not any(r["outcome"] == "skipped" for r, _ in members):
            winner = next((r for r, reason in members if not reason), None)
        eligible_winner = None
        duplicates = []
        for row, reason in members:
            if not reason:
                if row["outcome"] == "sent":
                    reason = "already sent"
                elif row["outcome"] == "failed" and (row is not winner or not options.retry_failed):
                    reason = "previously failed"
                elif row is not winner:
                    reason = "duplicate address"
                    if row["outcome"] is None:
                        duplicates.append(row)
            if reason:
                counts[reason] += 1
                counts["skipped"] += 1
                if reasons is not None:
                    reasons[row["user_id"]] = reason
            else:
                eligible_winner = row
        if prior_claim is not None:
            prior_duplicates.extend(duplicates)
            duplicates = []
        if eligible_winner is not None:
            candidates.append((eligible_winner, duplicates))
    return candidates, prior_duplicates


async def current_recipient(options, conn, row):
    # Called in the transaction that records the claim or duplicate. Lock the
    # current profile and active home membership only until that write commits.
    await conn.execute("SET LOCAL app.bypass_rls = 'on'")
    await conn.execute(LOCK_TIMEOUT_SQL)
    current = await conn.fetchrow(CURRENT_RECIPIENT_SQL, options.policy_version, row["user_id"])
    if current is None or current["address_key"] != row["address_key"] or exclusion(current, options):
        return None
    return current


async def record_duplicates(options, conn, rows, counts):
    for row in rows:
        try:
            async with conn.transaction():
                if await current_recipient(options, conn, row) is None:
                    counts["duplicate address"] -= 1
                    counts["changed since selection"] += 1
                else:
                    await conn.execute(DUPLICATE_SQL, row["user_id"], options.policy_version)
        except LockNotAvailableError:
            counts["duplicate address"] -= 1
            counts["lock timeout"] += 1


async def claim_recipient(options, conn, row, counts):
    try:
        async with conn.transaction():
            current = await current_recipient(options, conn, row)
            if current is None:
                counts["changed since selection"] += 1
                return None
            claimed = await conn.fetchval(CLAIM_SQL, row["user_id"], options.policy_version, options.retry_failed)
            if claimed is None:
                counts["claim unavailable"] += 1
                return None
            return current["email"].strip(" ")
    except LockNotAvailableError:
        counts["lock timeout"] += 1  # left for a later run: no ledger row, no send
        return None


async def deliver(options, conn, candidates, counts, send_email, sleep):
    html = html_part(options.body)
    consecutive_failures = 0
    next_pause = options.batch_size
    for row, duplicates in candidates:
        attempts = counts["sent"] + counts["failed"]
        if attempts >= options.max_per_run or consecutive_failures >= options.max_consecutive_failures:
            break
        if attempts == next_pause:
            if options.pause_seconds:
                await sleep(options.pause_seconds)
            next_pause += options.batch_size
        # Commit the uncertain outcome before contacting SMTP. A process
        # loss after server acceptance must never trigger an automatic repeat.
        recipient = await claim_recipient(options, conn, row, counts)
        counts["remainder"] -= 1
        if recipient is None:
            counts["skipped"] += 1
            continue
        try:
            accepted = await send_email(recipient_email=recipient, subject=options.subject,
                                        html_body=html, text_body=options.body)
        except Exception as exc:
            print(f"Mail error type: {type(exc).__name__}", file=sys.stderr)
            accepted = False
        if accepted:
            if await conn.execute(SENT_SQL, row["user_id"], options.policy_version) != "UPDATE 1":
                raise RuntimeError("The accepted delivery could not be recorded")
            counts["sent"] += 1
            consecutive_failures = 0
        else:
            counts["failed"] += 1
            consecutive_failures += 1
        # A cap, failure cutoff or interruption before the claim must leave
        # this group's other profiles eligible if the original winner leaves.
        await record_duplicates(options, conn, duplicates, counts)


async def run(options, conn, send_email=None, sleep=asyncio.sleep) -> int:
    """Run with a dedicated autocommit connection and, optionally, an injected mail transport."""
    if options.send and send_email is None:
        # Before the lock and any ledger write: missing settings must mark nobody.
        try:
            from app.domain.services.email_service import get_email_service

            service = get_email_service()
            send_email = service.send_email if service.sender_email and service.sender_password else None
        except Exception:
            send_email = None
        if send_email is None:
            print(SENDER_NOT_READY, file=sys.stderr)
            return 2
    counts = Counter()
    try:
        if options.send and not await conn.fetchval(LOCK_SQL, options.policy_version):
            print("Another send is running for this policy version.", file=sys.stderr)
            return 2
        try:
            async with conn.transaction(readonly=True, isolation="repeatable_read"):
                await conn.execute("SET LOCAL app.bypass_rls = 'on'")
                rows = await conn.fetch(RECIPIENT_SQL, options.policy_version)
            counts["profiles read"] = len(rows)
            if not rows and not options.allow_empty:
                print("0 rows read. Check row security, or use --allow-empty for an empty directory.", file=sys.stderr)
                return 2
            reasons = {}
            candidates, duplicates = plan_recipients(rows, options, counts, reasons)
            counts["in inactive account"] = sum(1 for row, _ in candidates if row["account_inactive"])
            if options.only_user and not any(row["user_id"] == options.only_user for row, _ in candidates):
                if options.only_user not in {row["user_id"] for row in rows}:
                    print("selected user not found", file=sys.stderr)
                else:
                    print(f"selected user is not eligible: {reasons.get(options.only_user, 'outside selection')}", file=sys.stderr)
                return 2
            counts["remainder"] = len(candidates)
            if not options.send:
                counts["would send"] = min(len(candidates), options.max_per_run)
                counts["remainder"] -= counts["would send"]
                return 0
            await record_duplicates(options, conn, duplicates, counts)
            await deliver(options, conn, candidates, counts, send_email, sleep)
            return 3 if counts["failed"] or counts["lock timeout"] else 0
        finally:
            if options.send:
                await conn.fetchval(UNLOCK_SQL, options.policy_version)
    except Exception as exc:
        print(f"Job error type: {type(exc).__name__}", file=sys.stderr)
        return 2
    finally:
        counts["of these, in an account that is not active"] = counts["in inactive account"]
        for label in ("profiles read", "would send", "sent", "failed", "skipped", "already sent",
                      "previously failed", "duplicate address", "remainder", "inactive", "unverified",
                      "no active membership", "platform staff", "partner customer", "not account admin",
                      "outside selection", "claim unavailable", "invalid address", "changed since selection",
                      "lock timeout", "of these, in an account that is not active"):
            print(f"{label}: {counts[label]}")


async def run_command(options):
    import asyncpg

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        from app.core.config import get_settings

        dsn = get_settings().database_url
    if not dsn:
        raise ValueError("Database connection required")
    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://", 1), timeout=15,
                                 command_timeout=COMMAND_TIMEOUT)
    try:
        return await run(options, conn)
    finally:
        await conn.close()


def main(argv=None) -> int:
    from app.core.log_redact import install_pii_log_redaction

    install_pii_log_redaction()
    options = parse_args(argv)
    try:
        return asyncio.run(run_command(options))
    except Exception as exc:
        print(f"Job error type: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
