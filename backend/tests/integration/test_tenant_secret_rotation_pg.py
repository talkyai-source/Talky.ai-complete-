"""A workspace replaces its own stored key on the real tables (PostgreSQL, CI only)."""
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest

from app.domain.services.secrets_manager import SecretNotCurrent, SecretsManager, SecretType
from tests.helpers.support_db import support_db  # noqa: F401 - synthetic users and a restricted database role

pytestmark = pytest.mark.integration
NAME = "crm-key"


async def _key(db, manager, tenant="a", **extra):
    return await manager.create(
        SecretType.TENANT_API_KEY, "tenant", db.tenants[tenant], {}, secret_name=NAME,
        created_by=db.users[f"{tenant}_user"], permissions={"permissions": ["*"]}, **extra)


@pytest.fixture
def manager(support_db):  # noqa: F811
    return SecretsManager(support_db.pool, master_key=b"k" * 32, redis_client=None)


async def _clean(db):
    await db.owner.execute("SET app.bypass_rls = 'on'")
    ids = list(db.tenants.values())
    await db.owner.execute("DELETE FROM secret_access_log WHERE tenant_id = ANY($1::uuid[])", ids)
    await db.owner.execute("UPDATE tenant_secrets SET rotated_to = NULL, rotated_from = NULL, is_active = FALSE "
                           "WHERE tenant_id = ANY($1::uuid[])", ids)
    await db.owner.execute("DELETE FROM tenant_secrets WHERE tenant_id = ANY($1::uuid[])", ids)


async def test_a_workspace_replaces_its_key_and_the_old_one_works_for_the_grace_period(support_db, manager):  # noqa: F811
    db, person, owner = support_db, support_db.users["a_user"], support_db.tenants["a"]
    try:
        first, first_key = await _key(db, manager)
        second, second_key = await manager.rotate(first, rotated_by=person, tenant_id=owner)
        third, third_key = await manager.rotate(second, rotated_by=person, tenant_id=owner)
        for secret_id, key in ((first, first_key), (second, second_key), (third, third_key)):
            assert (await manager.validate_api_key(key))["secret_id"] == secret_id
        rows = {row["secret_id"]: row for row in await db.owner.fetch(
            "SELECT secret_id, version, is_active, rotated_from, rotated_to, expires_at "
            "FROM tenant_secrets WHERE tenant_id = $1", owner)}
        assert [(rows[i]["version"], rows[i]["is_active"], rows[i]["rotated_from"], rows[i]["rotated_to"])
                for i in (first, second, third)] == [
            (1, True, None, second), (2, True, first, third), (3, True, second, None)]
        assert rows[first]["expires_at"] < datetime.now(timezone.utc) + timedelta(hours=25)

        # Only the current version can be replaced; the refused attempt leaves no row behind.
        with pytest.raises(SecretNotCurrent):
            await manager.rotate(first, rotated_by=person, tenant_id=owner)
        assert await db.owner.fetchval("SELECT count(*) FROM tenant_secrets WHERE tenant_id = $1", owner) == 3
        # Another workspace still cannot reach it.
        with pytest.raises(ValueError, match="not found"):
            await manager.rotate(third, rotated_by=db.users["b_user"], tenant_id=db.tenants["b"])
    finally:
        await _clean(db)


async def test_a_name_has_one_current_key_and_can_be_revoked_more_than_once(support_db, manager):  # noqa: F811
    db, person, owner = support_db, support_db.users["a_user"], support_db.tenants["a"]
    try:
        for _ in range(2):
            secret_id, _ = await _key(db, manager)
            assert await manager.revoke(secret_id, revoked_by=person, reason="test", tenant_id=owner)
        await _key(db, manager)
        with pytest.raises(asyncpg.UniqueViolationError):
            await _key(db, manager)
        await _key(db, manager, tenant="b")  # the same name in another workspace is a different key
    finally:
        await _clean(db)
