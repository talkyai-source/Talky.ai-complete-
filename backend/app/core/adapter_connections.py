"""One reusable asyncpg connection per synchronous adapter executor thread."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import contextvars
import logging
import os
import threading

import asyncpg

from app.core import db


logger = logging.getLogger(__name__)


class _Session:
    """Owned by one executor thread, including when it shuts down."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.connection = None
        self.dsn = None
        self.operation_deadline = None

    def terminate(self):
        conn, self.connection, self.dsn = self.connection, None, None
        if conn is not None and not conn.is_closed():
            conn.terminate()

    def __del__(self):
        # ThreadPoolExecutor clears thread-local state when a worker exits.
        with suppress(Exception):
            self.terminate()
        with suppress(Exception):
            self.loop.close()


_worker = threading.local()


def enabled() -> bool:
    return os.getenv("PG_ADAPTER_REUSE_CONNECTIONS", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


async def _bounded(operation):
    # PostgreSQL limits do not cover a stalled network connection.
    statement_ms, _ = db._transaction_timeout_settings()
    deadline = asyncio.timeout(2 * db._ACQUIRE_TIMEOUT_S + statement_ms / 1000)
    _worker.session.operation_deadline = deadline
    try:
        async with deadline:
            return await operation()
    except TimeoutError as exc:
        if deadline.expired():
            _worker.session.terminate()
            raise db.DatabasePoolTimeoutError("database operation timed out") from exc
        raise
    finally:
        _worker.session.operation_deadline = None


def _run(started, operation):
    started.set()
    if not hasattr(_worker, "session"):
        _worker.session = _Session()
    return _worker.session.loop.run_until_complete(_bounded(operation))


def run_on_worker(executor, operation):
    # The executor bounds the number of sessions, including sync callers.
    ctx = contextvars.copy_context()
    if hasattr(_worker, "session") and _worker.session.loop.is_running():
        raise RuntimeError("Nested synchronous adapter execution is unsupported")
    started = threading.Event()
    result = executor.submit(ctx.run, _run, started, operation)
    if not started.wait(db._ACQUIRE_TIMEOUT_S) and result.cancel():
        # A cancelled queued write must not run after we report a timeout.
        raise db.DatabasePoolTimeoutError("database adapter workers busy")
    return result.result()


async def acquire(dsn):
    session = getattr(_worker, "session", None)
    reuse = session is not None and session.loop is asyncio.get_running_loop() and enabled()
    if reuse and session.connection is not None:
        if not session.connection.is_closed() and session.dsn == dsn:
            return session.connection
        await discard()
    try:
        conn = await asyncpg.connect(dsn, timeout=db._ACQUIRE_TIMEOUT_S)
    except asyncio.TimeoutError as exc:
        raise db.DatabasePoolTimeoutError("database connect timed out") from exc
    try:
        await db._register_jsonb_codecs(conn)
    except BaseException:
        await conn.close()
        raise
    if reuse:
        session.connection, session.dsn = conn, dsn
    return conn


async def discard():
    if hasattr(_worker, "session"):
        _worker.session.terminate()


async def release(conn, failed):
    session = getattr(_worker, "session", None)
    if session is None or conn is not session.connection:
        await conn.close()
    elif failed or conn.is_closed() or conn.is_in_transaction():
        await discard()
    else:
        try:
            # The write has committed. A stalled reset must never turn it
            # into a retryable operation timeout. Bound cleanup separately.
            deadline = session.operation_deadline
            if deadline is not None and not deadline.expired():
                deadline.reschedule(None)
            async with asyncio.timeout(db._ACQUIRE_TIMEOUT_S):
                await conn.reset(timeout=db._ACQUIRE_TIMEOUT_S)
        except asyncio.CancelledError:
            await discard()
            raise
        except Exception as exc:
            # The transaction has committed. Avoid turning cleanup into a
            # retry of a successful write. Never reuse an uncertain session.
            await discard()
            logger.warning("Discarded adapter connection after reset error=%s", type(exc).__name__)
