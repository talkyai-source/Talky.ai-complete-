"""Exercise two online Alembic runners against an initialized disposable database."""
import asyncio
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from alembic.config import Config
from alembic.script import ScriptDirectory
import asyncpg
import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_upgrades_wait_for_the_transaction_lock():
    url = os.getenv("TEST_DATABASE_URL", "")
    parsed = urlsplit(url)
    if parsed.hostname not in {"localhost", "127.0.0.1"} or parsed.path != "/talky_test":
        pytest.skip("requires the local initialized talky_test database")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "Alembic"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1
    observer = await asyncpg.connect(url)
    children = []
    try:
        async with observer.transaction():
            await observer.execute("SELECT pg_advisory_xact_lock(72741009)")
            for _ in range(2):
                children.append(await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "alembic", "upgrade", "head",
                    cwd=ROOT, env=dict(os.environ, DATABASE_URL=url, MIGRATION_DATABASE_URL=url),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                ))
            async with asyncio.timeout(90):
                while True:
                    assert all(p.returncode is None for p in children)
                    waiting = await observer.fetchval(
                        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                        "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                        "AND classid = 0 AND objid = 72741009 AND NOT granted"
                    )
                    if waiting >= 2:
                        break
                    await asyncio.sleep(0.2)
        async with asyncio.timeout(90):
            assert await asyncio.gather(*(p.wait() for p in children)) == [0, 0]
        assert [r[0] for r in await observer.fetch("SELECT version_num FROM alembic_version")] == heads
    finally:
        for child in children:
            if child.returncode is None:
                child.kill()
                await child.wait()
        await observer.close()
