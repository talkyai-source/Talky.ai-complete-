"""
Alembic migration environment — async PostgreSQL via asyncpg.

Reads MIGRATION_DATABASE_URL when supplied, otherwise DATABASE_URL.
Supports both:
  - offline mode: generates SQL without a live DB connection
  - online mode:  runs migrations against a live asyncpg pool
"""
import asyncio
import os
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# ---------------------------------------------------------------------------
# Alembic config object — gives access to alembic.ini values
# ---------------------------------------------------------------------------
config = context.config

# Set up Python logging from alembic.ini [loggers] section
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# ---------------------------------------------------------------------------
# Migration credentials may be supplied separately from application credentials.
# ---------------------------------------------------------------------------
_db_url = os.getenv("MIGRATION_DATABASE_URL", os.getenv("DATABASE_URL"))
if not _db_url:
    raise RuntimeError(
        "MIGRATION_DATABASE_URL or DATABASE_URL is required for Alembic migrations."
    )

# Feed the DSN directly to asyncpg, as the application does. SQLAlchemy otherwise
# turns URI query fields such as sslmode/sslrootcert into unsupported connect()
# keyword arguments. Keeping the DSN out of ConfigParser also preserves percent-
# encoded credentials without interpolation or accidental credential logging.
if _db_url.startswith("postgresql+asyncpg://"):
    _db_url = _db_url.replace("postgresql+asyncpg://", "postgresql://", 1)

config.set_main_option("sqlalchemy.url", "postgresql+asyncpg://")

# ---------------------------------------------------------------------------
# target_metadata: set this if you use SQLAlchemy ORM models for autogenerate.
# Talky.ai uses raw SQL / asyncpg — leave as None and write migrations manually.
# To enable autogenerate later: import your Base.metadata here.
# ---------------------------------------------------------------------------
target_metadata = None


# ---------------------------------------------------------------------------
# Offline mode — emit SQL to stdout without a DB connection
# ---------------------------------------------------------------------------
def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


# ---------------------------------------------------------------------------
# Online mode — connect to a live DB and run migrations
# ---------------------------------------------------------------------------
def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        # Lock the alembic_version table during migration to prevent
        # concurrent migration runs on multi-instance deploys
        transaction_per_migration=False,
    )
    with context.begin_transaction():
        # The app role has neither SUPERUSER nor BYPASSRLS (since 2026-08-30)
        # and the tenant tables are FORCE ROW LEVEL SECURITY. Without a
        # tenant GUC every policy evaluates false, so a migration's data
        # preflight SELECTs see ZERO rows and pass vacuously — proven on
        # production 2026-09-05 (leads=0, dialer_jobs=0 on this connection;
        # 34133 / 25510 with the bypass). Every canonical policy honours
        # app.bypass_rls; set it transaction-locally so migrations read the
        # whole table. DDL and constraint VALIDATE were never subject to RLS.
        # Serialize online migrators before Alembic reads its version table.
        # PostgreSQL releases this transaction lock on commit or rollback.
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(72741009)")
        connection.exec_driver_sql("SET LOCAL app.bypass_rls = 'true'")
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,  # No pooling for migration runs
        connect_args={"dsn": _db_url},
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
