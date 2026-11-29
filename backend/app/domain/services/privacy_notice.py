"""Read and record policy notice dismissals for a signed-in person."""
from contextlib import nullcontext
import logging

logger = logging.getLogger(__name__)


async def dismissed_versions(conn, user_id: str) -> list[str]:
    try:
        # Isolate this optional read from the profile's outer transaction.
        # Read-only connection adapters without transactions need no savepoint.
        async with getattr(conn, "transaction", nullcontext)():
            row = await conn.fetchrow(
                """
                SELECT COALESCE(array_agg(policy_version ORDER BY policy_version), ARRAY[]::text[]) AS versions
                FROM (
                    SELECT policy_version FROM privacy_notice_dismissals
                    WHERE user_id = $1::uuid
                    ORDER BY policy_version DESC LIMIT 20
                ) AS recent
                """,
                user_id,
            )
        return (row.get("versions") or []) if row else []
    except Exception as exc:
        logger.warning("privacy_notice_read_failed type=%s", type(exc).__name__)
        return []


async def record_dismissal(conn, user_id: str, policy_version: str):
    row = await conn.fetchrow(
        """
        INSERT INTO privacy_notice_dismissals (user_id, policy_version)
        VALUES ($1::uuid, $2)
        ON CONFLICT (user_id, policy_version) DO NOTHING
        RETURNING policy_version, dismissed_at
        """,
        user_id, policy_version,
    )
    if row is None:
        # A separate statement can see a concurrent winner after the insert waited.
        row = await conn.fetchrow(
            """
            SELECT policy_version, dismissed_at FROM privacy_notice_dismissals
            WHERE user_id = $1::uuid AND policy_version = $2
            """,
            user_id, policy_version,
        )
    return row
