"""Standby ownership loop for the call process (two application servers).

Only the call process that holds the telephony owner lock connects ARI and
serves calls; a call process without it is a standby. ``app.main`` starts the
loop below after the boot claim and keeps the task (it is cancelled and awaited
at shutdown with the other listener tasks).

Two settings, both unset by default:

* ``TELEPHONY_STANDBY_RETRY_FOREVER`` - unset: today's loop, six more tries
  50 s apart, then stop (only a standby gets one). Set: every call process gets
  a loop that runs as long as the process does. A standby keeps trying every
  50 s plus a small jitter; an owner waits until the state backend reports the
  lock lost (or the owner flag is found down) and then becomes a standby that
  keeps trying. While the process drains it takes nothing.
* ``TELEPHONY_OWNERSHIP_STRICT`` - unset: today's choice, strict only for
  production with inbound on. Set: strict claim and heartbeat everywhere, so a
  Redis error never makes this process the owner (the plain claim grants the
  lock on a Redis error: ``session_registry.try_acquire_ari_ownership``).

One log line per change of state, not one per try.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

RETRY_FOREVER_SETTING = "TELEPHONY_STANDBY_RETRY_FOREVER"
OWNERSHIP_STRICT_SETTING = "TELEPHONY_OWNERSHIP_STRICT"

# Today's bounded retry: on one server it covers a restart (the dead
# predecessor's lock lapses within ~60 s).
LEGACY_ATTEMPTS = 6
RETRY_PERIOD_S = 50.0
# Spreads two standbys' tries apart; small against the 60 s lock TTL.
RETRY_JITTER_S = 5.0
LOOP_TASK_NAME = "telephony_standby_loop"

_ON = {"1", "true", "yes", "on"}


def _setting_on(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in _ON


def retry_forever_enabled() -> bool:
    return _setting_on(RETRY_FOREVER_SETTING)


def ownership_strict_enabled() -> bool:
    return _setting_on(OWNERSHIP_STRICT_SETTING)


def strict_ownership_selected(
    *,
    strict_validation: bool,
    production_inbound_enabled: bool,
    state_backend: Any,
) -> bool:
    """Today's rule, or the strict setting on a backend that has a strict claim.

    The memory backend has no lock and no Redis to fail on: it stays the
    plain, always-owner path whatever the setting says.
    """
    if strict_validation and production_inbound_enabled:
        return True
    return ownership_strict_enabled() and callable(
        getattr(state_backend, "acquire_telephony_ownership_strict", None)
    )


def standby_retry_note() -> str:
    """The last sentence of the "TELEPHONY NOT ACTIVE" line."""
    if retry_forever_enabled():
        return (
            "Will keep retrying ownership every ~%.0fs for as long as this "
            "process runs (standby)." % RETRY_PERIOD_S
        )
    return "Will retry ownership for ~5 minutes."


async def acquire_ownership(state_backend: Any, *, strict: bool) -> bool:
    if strict:
        return await state_backend.acquire_telephony_ownership_strict()
    return await state_backend.acquire_telephony_ownership()


async def keep_lock_renewed_or_fenced(state_backend: Any) -> None:
    """Run the heartbeat loop after a strict heartbeat start failed.

    ``start_heartbeat_strict`` switches the backend to strict renewal before
    its first write, so the loop started here renews strictly: it keeps the
    lock while Redis answers and fences this process (drops the owner flag,
    drains local media) once ownership cannot be verified for the fence
    deadline. Without it an owner whose first write failed would hold the lock
    with nobody renewing it, and another process would take it after the TTL
    while this one still served calls.
    """
    await state_backend.start_heartbeat()


async def _start_heartbeat(state_backend: Any, *, strict: bool) -> None:
    if not strict:
        await state_backend.start_heartbeat()
        return
    try:
        await state_backend.start_heartbeat_strict()
    except Exception:
        await keep_lock_renewed_or_fenced(state_backend)
        raise


async def _take_over(connect: Callable[[], Awaitable[Any]]) -> None:
    await connect()
    # Delayed ownership is a real takeover boundary too. Run recovery
    # immediately; waiting for the next watchdog tick leaves stale linked PSTN
    # legs live for up to another interval after ARI becomes available.
    try:
        from app.domain.services.telephony.lifecycle import (
            recover_orphaned_calls,
            wait_for_telephony_application,
        )

        await wait_for_telephony_application()
        recovered = await recover_orphaned_calls()
        if recovered:
            logger.info(
                "telephony delayed-owner recovery: reclaimed %d orphaned call(s)",
                recovered,
            )
    except Exception as recovery_exc:
        logger.warning(
            "Telephony delayed-owner recovery failed (watchdog will retry): %s",
            recovery_exc,
        )


async def retry_six_times(
    state_backend: Any,
    connect: Callable[[], Awaitable[Any]],
    *,
    strict: bool,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> bool:
    """Today's standby retry, moved here unchanged from ``app.main``.

    On a single-worker deploy the usual cause is a RESTART: the old process
    died holding the lock (expires ~60s), the new one tried ONCE at boot and
    gave up, leaving telephony 503'ing until a manual /connect or another
    restart (observed 2026-07-08: 6+ min of failed originations after a
    deploy). Retry for a few minutes; a genuine second worker keeps failing
    acquire and nothing changes.
    """
    for attempt in range(1, LEGACY_ATTEMPTS + 1):  # ~5 minutes of coverage
        await sleep(RETRY_PERIOD_S)
        try:
            if await acquire_ownership(state_backend, strict=strict):
                if strict:
                    await state_backend.start_heartbeat_strict()
                else:
                    await state_backend.start_heartbeat()
                logger.info(
                    "Telephony ownership acquired on retry %d — connecting ARI",
                    attempt,
                )
                await _take_over(connect)
                return True
        except Exception as exc:  # noqa: BLE001 — keep retrying
            logger.warning(
                "telephony_ownership_retry_failed attempt=%d err=%s",
                attempt,
                exc,
            )
    logger.critical(
        "Telephony ownership NOT acquired after retries — this process "
        "will keep 503ing telephony routes (another owner is alive, or "
        "the lock backend is unhealthy)."
    )
    return False


class _StateLog:
    """Logs a line only when the loop's state changes."""

    def __init__(self) -> None:
        self.last: Optional[str] = None

    def note(self, state: str, level: int, msg: str, *args: Any) -> None:
        if state == self.last:
            return
        self.last = state
        logger.log(level, msg, *args)


async def retry_forever(
    state_backend: Any,
    connect: Callable[[], Awaitable[Any]],
    *,
    strict: bool,
    owner_now: bool,
    lost: asyncio.Event,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    should_stop: Optional[Callable[[], bool]] = None,
    period: float = RETRY_PERIOD_S,
    jitter: float = RETRY_JITTER_S,
    uniform: Callable[[float, float], float] = random.uniform,
) -> None:
    """Owner or standby, for as long as the process runs.

    ``lost`` is set by the state backend once it has fenced this process off
    the lock. Only cancellation (shutdown) ends the loop.
    """
    if should_stop is None:
        from app.core import readiness

        should_stop = readiness.is_draining
    log = _StateLog()
    owner = owner_now
    if owner:
        log.note("owner", logging.INFO, "telephony_standby state=owner strict=%s", strict)
    else:
        log.note(
            "standby",
            logging.WARNING,
            "telephony_standby state=standby strict=%s: another process holds "
            "the phone lock; trying every %.0f-%.0fs while this process runs",
            strict,
            period,
            period + jitter,
        )
    tries = 0
    while True:
        if owner:
            try:
                await asyncio.wait_for(lost.wait(), timeout=period)
            except asyncio.TimeoutError:
                pass
            if not lost.is_set() and state_backend.is_telephony_owner():
                continue
            owner = False
            tries = 0
            log.note(
                "standby",
                logging.WARNING,
                "telephony_standby state=standby strict=%s: this process lost "
                "the phone lock; trying again every %.0f-%.0fs",
                strict,
                period,
                period + jitter,
            )
            continue
        await sleep(period + uniform(0.0, jitter))
        if should_stop():
            log.note(
                "draining",
                logging.WARNING,
                "telephony_standby state=draining: not taking the phone lock "
                "while this process drains",
            )
            continue
        tries += 1
        # A loss reported before this claim belongs to an earlier ownership
        # (or to a standby's own heartbeat fence): only a later one counts.
        lost.clear()
        try:
            acquired = await acquire_ownership(state_backend, strict=strict)
        except Exception as exc:  # noqa: BLE001 — a Redis error is never ownership
            log.note(
                "unverified",
                logging.WARNING,
                "telephony_standby state=standby: the phone lock could not be "
                "checked (%s); staying standby",
                type(exc).__name__,
            )
            continue
        if not acquired:
            log.note(
                "standby",
                logging.INFO,
                "telephony_standby state=standby: another process holds the phone lock",
            )
            continue
        try:
            await _start_heartbeat(state_backend, strict=strict)
            await _take_over(connect)
        except Exception as exc:  # noqa: BLE001 — retried on the next try
            log.note(
                "takeover_failed",
                logging.WARNING,
                "telephony_standby take-over failed on try %d: %s; retrying",
                tries,
                exc,
            )
            continue
        owner = True
        log.note(
            "owner",
            logging.WARNING,
            "telephony_standby state=owner: took the phone lock on try %d and connected ARI",
            tries,
        )
        tries = 0


def start_standby_loop(
    state_backend: Any,
    connect: Callable[[], Awaitable[Any]],
    *,
    strict: bool,
    owner_now: bool,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    should_stop: Optional[Callable[[], bool]] = None,
) -> Optional[asyncio.Task]:
    """Start this call process's ownership loop; the caller keeps the task.

    Settings unset: a standby gets today's six tries and an owner gets no
    loop (``None``). ``TELEPHONY_STANDBY_RETRY_FOREVER``: both get the loop.
    """
    if not retry_forever_enabled():
        if owner_now:
            return None
        return asyncio.create_task(
            retry_six_times(state_backend, connect, strict=strict, sleep=sleep),
            name=LOOP_TASK_NAME,
        )
    lost = asyncio.Event()
    # Registered before the task runs, so no loss can slip past it.
    watch = getattr(state_backend, "add_ownership_loss_callback", None)
    if callable(watch):
        watch(lost.set)
    return asyncio.create_task(
        retry_forever(
            state_backend,
            connect,
            strict=strict,
            owner_now=owner_now,
            lost=lost,
            sleep=sleep,
            should_stop=should_stop,
        ),
        name=LOOP_TASK_NAME,
    )
