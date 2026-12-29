"""Remember AppSumo deliveries that were not applied, so the health watch can report them.

Redis holds digests and times only, never a payload or license key. An entry
disappears when the same delivery succeeds on a retry, or after a week. Losing
Redis loses the reminder, not the event: AppSumo gets an error and may resend.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time

FAILED_KEY = "talky:appsumo:deliveries:failed"
REFUSED_KEY = "talky:appsumo:deliveries:refused"
KEEP_SECONDS = 7 * 86400
KEEP_ENTRIES = 500
# One stray request proves nothing. A wrong signing key refuses every delivery.
REFUSED_WINDOW_SECONDS = 86400
REFUSED_ALERT_COUNT = 3
_TIMEOUT_SECONDS = 0.4
logger = logging.getLogger(__name__)


def body_mark(raw: bytes) -> bytes:
    return hashlib.sha256(raw).digest()


async def _write(redis, build) -> None:
    """The acknowledgement never depends on this record."""
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            async with redis.pipeline(transaction=True) as batch:
                build(batch)
                await batch.execute()
    except Exception as exc:
        logger.warning("AppSumo delivery record unavailable error_type=%s", type(exc).__name__)


async def note_failed(redis, mark: bytes) -> None:
    def build(batch):
        batch.zadd(FAILED_KEY, {mark.hex(): time.time()})
        batch.zremrangebyrank(FAILED_KEY, 0, -(KEEP_ENTRIES + 1))
        batch.expire(FAILED_KEY, KEEP_SECONDS)

    await _write(redis, build)


async def note_applied(redis, marks: list[bytes]) -> None:
    await _write(redis, lambda batch: batch.zrem(FAILED_KEY, *(mark.hex() for mark in marks)))


async def note_refused(redis) -> None:
    def build(batch):
        batch.incr(REFUSED_KEY)
        batch.expire(REFUSED_KEY, REFUSED_WINDOW_SECONDS, nx=True)

    await _write(redis, build)


async def read_failures(redis) -> tuple[int, int]:
    """Unapplied deliveries of the last week and refused signatures of the current day."""
    async with asyncio.timeout(_TIMEOUT_SECONDS):
        failed = await redis.zcount(FAILED_KEY, time.time() - KEEP_SECONDS, "+inf")
        refused = await redis.get(REFUSED_KEY)
    return int(failed), int(refused or 0)
