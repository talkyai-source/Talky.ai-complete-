"""Use connection-local temporary tables, never application media or a real bucket."""
import io
import os
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest

from scripts import copy_local_media_to_object_storage as media


class Objects:
    blob = None

    def put_object(self, **kwargs):
        self.blob = kwargs["Body"].read()

    def get_object(self, **kwargs):
        return {"Body": io.BytesIO(self.blob), "ContentLength": len(self.blob)}


@pytest.mark.asyncio
async def test_cleanup_lock_hold_claim_tenant_scope_and_commit_order(tmp_path, monkeypatch):
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn or urlsplit(dsn).hostname not in ("localhost", "127.0.0.1", "::1"):
        pytest.skip("local PostgreSQL required")
    conn = await asyncpg.connect(dsn)
    other = await asyncpg.connect(dsn)
    tenant, foreign, item, call = [uuid4() for _ in range(4)]
    monkeypatch.setenv("LOCAL_RECORDINGS_DIR", str(tmp_path))
    source = tmp_path / str(tenant) / "campaign" / f"{call}.wav"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"recording")
    store = Objects()

    async def fixture_operator(db, principal):
        assert db is conn and principal == tenant

    monkeypatch.setattr(media, "bind_operator", fixture_operator)

    async def move(client=store, delete=False):
        return await media.migrate(conn, tenant, ["recording"], [tenant], False, client, "bucket", "region", delete)

    try:
        await conn.execute("""
            CREATE TEMP TABLE recordings_s3(id uuid, tenant_id uuid, call_id uuid, s3_bucket text,
                s3_key text, file_size_bytes bigint, mime_type text, s3_region text, status text);
            CREATE TEMP TABLE admin_media_deletion_intents(tenant_id uuid, resource_type text, resource_id uuid);
            CREATE TEMP TABLE suspension_events(suspension_type text, is_active bool, restored_at timestamptz,
                suspended_until timestamptz, target_type text, target_id uuid);
            CREATE TEMP TABLE tenants(id uuid, white_label_partner_id uuid);
        """)
        await conn.executemany("""INSERT INTO recordings_s3 VALUES
            ($1,$2,$3,'local',$4,9,'audio/wav','local','uploaded')""",
            [(item, scope, call, str(source)) for scope in (tenant, foreign)])
        await other.execute("SELECT pg_advisory_lock($1::bigint)", media.CLEANUP_LOCK)
        with pytest.raises(media.CopyError, match="cleanup"):
            await move()
        await other.execute("SELECT pg_advisory_unlock($1::bigint)", media.CLEANUP_LOCK)
        assert await move(None) == {"would_copy": 1}
        await conn.execute("INSERT INTO suspension_events VALUES ('COMPLIANCE',true,NULL,NULL,'tenant',$1)", tenant)
        assert await move() == {"skipped": 1}
        await conn.execute("DELETE FROM pg_temp.suspension_events WHERE target_id=$1", tenant)
        await conn.execute("INSERT INTO admin_media_deletion_intents VALUES ($1,'recording',$2)", tenant, item)
        assert await move() == {"skipped": 1}
        assert store.blob is None
        await conn.execute("DELETE FROM pg_temp.admin_media_deletion_intents WHERE tenant_id=$1", tenant)
        assert await move(delete=True) == {"deleted_local": 1}
        assert not source.exists() and store.blob == b"recording"
        assert await conn.fetchval("SELECT s3_bucket FROM recordings_s3 WHERE tenant_id=$1", foreign) == "local"
        assert await conn.fetchval("SELECT s3_key FROM recordings_s3 WHERE tenant_id=$1", tenant) == (
            f"{tenant}/campaign/{call}.wav"
        )
        assert await other.fetchval("SELECT pg_try_advisory_lock($1::bigint)", media.CLEANUP_LOCK)
    finally:
        await other.close()
        await conn.close()
