"""Stand-ins shared by the ``test_route_behaviour_b_*`` HTTP tests.

Only the outer edges are faked: the database pool, the table client and the
signed-in account. This module holds no tests.
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request

from app.api.v1.dependencies import CurrentUser, get_current_user
from app.core.security.api_security import rate_limit_dependency

WORKSPACE = "11111111-1111-4111-8111-111111111111"
OTHER_WORKSPACE = "22222222-2222-4222-8222-222222222222"


def account(role="tenant_admin", tenant_id=WORKSPACE, user_id=None) -> CurrentUser:
    return CurrentUser(id=user_id or str(uuid4()), email="person@example.com", tenant_id=tenant_id, role=role)


def build_app(*routers, user=None, overrides=None, prefix="/api/v1") -> FastAPI:
    """The real router(s). ``user=None`` keeps the real sign-in dependency."""
    app = FastAPI()
    for router in routers:
        app.include_router(router, prefix=prefix)
    app.dependency_overrides[rate_limit_dependency] = lambda: None
    if user is not None:
        def signed_in(request: Request):
            request.state.authenticated_user_id = user.id
            request.state.authenticated_session_id = str(uuid4())
            return user

        app.dependency_overrides[get_current_user] = signed_in
    app.dependency_overrides.update(overrides or {})
    return app


async def call(app, method, url, **kwargs) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://api.example.com") as client:
        return await client.request(method, url, **kwargs)


class _Ctx:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    """Answers by SQL fragment; the first matching rule wins. Records every statement."""

    def __init__(self, rules):
        self.rules = list(rules)
        self.log: list[tuple[str, str, tuple]] = []

    def transaction(self, **_kwargs):
        return _Ctx(self)

    def is_in_transaction(self):
        return True

    def _run(self, method, sql, args):
        flat = " ".join(sql.split())
        self.log.append((method, flat, args))
        for needle, result in self.rules:
            if needle in flat:
                if isinstance(result, BaseException):
                    raise result
                return result(*args) if callable(result) else result
        return {"execute": "OK", "fetch": [], "fetchrow": None, "fetchval": None}[method]

    async def execute(self, sql, *args):
        return self._run("execute", sql, args)

    async def fetch(self, sql, *args):
        return self._run("fetch", sql, args)

    async def fetchrow(self, sql, *args):
        return self._run("fetchrow", sql, args)

    async def fetchval(self, sql, *args):
        return self._run("fetchval", sql, args)

    def statements(self, needle):
        return [(sql, args) for _method, sql, args in self.log if needle in sql]


class FakePool:
    def __init__(self, *rules):
        self.conn = FakeConn(rules)

    def acquire(self, *_args, **_kwargs):
        return _Ctx(self.conn)


def admin_rules(actor_id, *, role="platform_admin"):
    """Answers for the in-transaction "is this still a platform admin" check."""
    row = {
        "id": actor_id, "email": "admin@example.com", "name": "Admin", "profile_role": role,
        "tenant_id": None, "is_active": True, "is_verified": True, "business_name": None,
        "minutes_allocated": None, "minutes_used": None, "membership_status": None, "membership_role": None,
    }
    return [
        ("FROM user_profiles up LEFT JOIN tenants", row),
        ("SHOW transaction_isolation", "read committed"),
    ]


class _Query:
    def __init__(self, db, table):
        self.db, self.table, self.op, self.payload = db, table, "select", None
        self.filters: list[tuple[str, str, object]] = []
        self.one = False

    def select(self, *_a, **_k):
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def eq(self, column, value):
        self.filters.append(("eq", column, value))
        return self

    def neq(self, column, value):
        self.filters.append(("neq", column, value))
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def single(self):
        self.one = True
        return self

    def _matches(self, row):
        return all((str(row.get(c)) == str(v)) is (kind == "eq") for kind, c, v in self.filters)

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.op == "insert":
            added = [dict(item) for item in (self.payload if isinstance(self.payload, list) else [self.payload])]
            for item in added:
                item.setdefault("id", str(uuid4()))
            rows.extend(added)
            found = added
        else:
            found = [row for row in rows if self._matches(row)]
            if self.op == "update":
                for row in found:
                    row.update(self.payload)
        self.db.log.append((self.table, self.op, list(self.filters), self.payload))
        data = [dict(row) for row in found]
        if self.one:
            data = data[0] if data else None
        return SimpleNamespace(data=data, error=None, count=len(found))


class TableDB:
    """In-memory ``.table()`` client that really applies ``eq``/``neq`` filters."""

    def __init__(self, pool=None, **tables):
        self.tables = {name: [dict(row) for row in rows] for name, rows in tables.items()}
        self.pool = pool
        self.log: list[tuple] = []

    def table(self, name):
        return _Query(self, name)

    def writes(self):
        return [entry for entry in self.log if entry[1] != "select"]
