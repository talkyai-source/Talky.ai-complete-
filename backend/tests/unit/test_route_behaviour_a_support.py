"""Shared fake database pool for the ``test_route_behaviour_a_*`` files.

Holds no tests. Only the database edge is faked: each test supplies a
``handler(kind, sql, args)`` that answers the queries the real code sends, and
every statement is recorded so a test can assert what was written.
"""
from __future__ import annotations

from contextlib import asynccontextmanager


class _Conn:
    def __init__(self, pool: "FakePool") -> None:
        self._pool = pool

    def _run(self, kind, sql, args):
        sql = " ".join(sql.split())
        self._pool.statements.append((kind, sql, args))
        return self._pool.handler(kind, sql, args)

    async def fetch(self, sql, *args, **_):
        return self._run("fetch", sql, args) or []

    async def fetchrow(self, sql, *args, **_):
        return self._run("fetchrow", sql, args)

    async def fetchval(self, sql, *args, **_):
        return self._run("fetchval", sql, args)

    async def execute(self, sql, *args, **_):
        return self._run("execute", sql, args) or "OK"

    @asynccontextmanager
    async def transaction(self):
        yield


class FakePool:
    def __init__(self, handler=None) -> None:
        self.handler = handler or (lambda kind, sql, args: None)
        self.statements: list[tuple] = []

    @asynccontextmanager
    async def acquire(self, **_):
        yield _Conn(self)

    def matching(self, fragment: str) -> list[tuple]:
        return [item for item in self.statements if fragment in item[1]]
