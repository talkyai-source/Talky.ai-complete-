"""Keep resource-limit errors attached to writes made by the HTTP client.

The compatibility adapter normally returns an error string after rollback.
A resource endpoint may then report a generic failure. Preserve the database
exception for these writes so the HTTP handler can respond to a known limit
without interpreting arbitrary text as an entitlement decision.
"""
from contextvars import ContextVar

from asyncpg import CheckViolationError

from app.core.postgres_adapter import Client, QueryBuilder
from app.domain.services.appsumo.messages import limit_code

_limit: ContextVar[CheckViolationError | None] = ContextVar("resource_limit", default=None)


class _ResourceQuery(QueryBuilder):
    async def _execute_with_conn(self, conn):
        try:
            return await super()._execute_with_conn(conn)
        except CheckViolationError as exc:
            if self.query_type in {"insert", "upsert", "update"} and limit_code(exc) is not None:
                _limit.set(exc)
            # Always let the adapter unwind its transaction and release the connection.
            raise

    async def _execute_async(self):
        token = _limit.set(None)
        try:
            result = await super()._execute_async()
            conflict = _limit.get()
            if conflict is not None:
                raise conflict
            return result
        finally:
            _limit.reset(token)


class ResourceClient(Client):
    def table(self, name: str) -> QueryBuilder:
        if name in {"tenant_users", "campaigns", "calls"}:
            return _ResourceQuery(self.pool, name)
        return super().table(name)
