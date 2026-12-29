"""Two buyers keep their licenses, minutes and sign-ins through three database restores.

Opt-in. Run this file alone with the database and settings that the buyer
journey uses (docs/appsumo_activation.md): an isolated PostgreSQL on 127.0.0.1
and a new, empty, fully migrated launch_buyer_<32 hex digits>_test database.
That database is only read. The account needs permission to create databases
and roles. pg_dump and pg_restore come from PATH or TALKY_BACKUP_PG_BIN.

Each stage runs in its own Python process, on its own restored copy, with an
empty simulated Redis and a temporary role that row policies apply to. Buyers,
codes, minutes and mail are synthetic. Copies and roles are always removed.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

import asyncpg
import pytest
from fakeredis.aioredis import FakeRedis

from app.domain.services.appsumo import codes
from scripts.verify_admin_runtime_privileges import contract
from tests.integration.test_appsumo_buyer import _browser, _signup, _target, buyers as buyers
from tests.integration.test_appsumo_http import API, BASE, FRONTEND

pytestmark = pytest.mark.integration

BACKEND = Path(__file__).resolve().parents[2]
RESULT, FAILURE = "STAGE_RESULT ", "STAGE_FAILURE "
TEMPORARY_ROLE = re.compile(r"(buyer_http|restored_http)_[0-9a-f]{32}")
# Rows of these tables belong to one workspace. The first buyer alone has a billing record.
WORKSPACE_TABLES = ("tenant_users", "user_profiles", "appsumo_licenses", "billing_ledger", "campaigns",
                    "tenant_ai_configs")
NEVER_USED = ("billing_checkout_attempts", "topup_orders", "subscriptions", "paypal_subscriptions",
              "dialer_jobs", "calls")
APPSUMO_TABLES = """SELECT relname FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind='r'
    AND (relname LIKE 'appsumo_%' OR relname IN ('supplier_charge_statements','tenant_supplier_charges'))"""


class StageFailed(AssertionError):
    """A stage process or a PostgreSQL tool stopped. Carries no input or output values."""


class UnexpectedStatus(AssertionError):
    """The text holds two status codes and nothing else, so a stage may report it."""


# ── The rehearsal: databases, roles, dumps and stage processes ──────────────

def _client_tools(server_version):
    """Paths of pg_dump and pg_restore, or a skip that names what is missing."""
    folder = os.environ.get("TALKY_BACKUP_PG_BIN")
    found = {name: shutil.which(name, path=folder) for name in ("pg_dump", "pg_restore")}
    if not all(found.values()):
        pytest.skip("Not run: needs pg_dump and pg_restore on PATH or in TALKY_BACKUP_PG_BIN")
    for path in found.values():
        text = subprocess.run([path, "--version"], check=True, capture_output=True, text=True, timeout=30).stdout
        if int(re.search(r"\(PostgreSQL\)\s+(\d+)", text)[1]) < server_version // 10000:
            pytest.skip("Not run: pg_dump and pg_restore are older than the server")
    return found


async def _contents(dsn):
    """Row count and digest of every table, plus sequences and row policies."""
    conn = await asyncpg.connect(dsn, timeout=15, command_timeout=60)
    try:
        async with conn.transaction(readonly=True):
            await conn.execute("SET LOCAL app.bypass_rls='on'")
            await conn.execute("SET LOCAL timezone='UTC'")
            seen = {}
            for table in await conn.fetch(
                    """SELECT format('%I.%I',n.nspname,c.relname) AS name,c.relrowsecurity,c.relforcerowsecurity
                       FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname='public' AND c.relkind IN ('r','p') ORDER BY 1"""):
                rows = await conn.fetchrow(
                    f"""SELECT count(*),md5(coalesce(string_agg(t::text,chr(10) ORDER BY t::text COLLATE "C"),''))
                        FROM {table['name']} t""")
                seen[table["name"]] = (*table, *rows)
            seen["sequences"] = [tuple(r) for r in await conn.fetch(
                "SELECT sequencename,last_value FROM pg_sequences WHERE schemaname='public' ORDER BY 1")]
            seen["policies"] = [tuple(r) for r in await conn.fetch(
                """SELECT tablename,policyname,permissive,roles::text,cmd,qual,with_check
                   FROM pg_policies WHERE schemaname='public' ORDER BY 1,2""")]
            return seen
    finally:
        await conn.close()


class Rehearsal:
    def __init__(self, dsn, folder):
        self.dsn, self.folder = dsn, folder
        self.source = urlsplit(dsn).path[1:]
        self.databases, self.summaries, self.restores = [], [], []
        self.owned_oids, self.owned_roles = {}, set()
        self.signing_secret = secrets.token_hex(48)

    async def __aenter__(self):
        self.owner = await asyncpg.connect(self.dsn, timeout=15, command_timeout=120)
        try:
            assert await self.owner.fetchval("SELECT current_database()") == self.source
            assert not await self.owner.fetchval(
                "SELECT EXISTS(SELECT 1 FROM user_profiles) OR EXISTS(SELECT 1 FROM tenants)")
            self.tools = _client_tools(int(await self.owner.fetchval("SHOW server_version_num")))
            self.first_roles = await self.roles()
            self.empty = await self.dump(self.source)
        except BaseException:
            await self.owner.close()
            raise
        return self

    async def roles(self):
        names = await self.owner.fetch("SELECT rolname FROM pg_roles")
        return {row["rolname"] for row in names if TEMPORARY_ROLE.fullmatch(row["rolname"])}

    async def _grantees(self):
        """Only roles with privileges in a database this rehearsal created."""
        if not self.owned_oids:
            return set()
        rows = await self.owner.fetch(
            """SELECT DISTINCT r.rolname, r.oid
               FROM pg_catalog.pg_shdepend d JOIN pg_catalog.pg_roles r ON r.oid=d.refobjid
               WHERE d.refclassid='pg_authid'::regclass AND d.deptype='a'
                 AND d.dbid=ANY($1::oid[]) AND NOT (r.rolsuper OR r.rolbypassrls OR r.rolcanlogin)""",
            list(self.owned_oids.values()))
        return {(r["rolname"], r["oid"]) for r in rows
                if TEMPORARY_ROLE.fullmatch(r["rolname"]) and r["rolname"] not in self.first_roles}

    def url(self, name):
        return self.dsn[:-len(self.source)] + name

    async def _run(self, label, command, *, env, data=None, timeout=300):
        try:
            done = await asyncio.to_thread(subprocess.run, command, input=data, capture_output=True, env=env,
                                           cwd=BACKEND, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise StageFailed(f"{label} did not finish in {timeout} seconds") from None
        if done.returncode:
            # Report where it stopped. Errors can quote rows and codes, so never repeat their text.
            where = [line[len(FAILURE):] for line in done.stderr.decode("utf-8", "replace").splitlines()
                     if line.startswith(FAILURE)]
            raise StageFailed(f"{label} failed with exit code {done.returncode} {' '.join(where)}")
        return done.stdout

    async def _postgres(self, tool, *options, data=None):
        target = urlsplit(self.dsn)
        env = {**_system_environment(), "PGHOST": target.hostname, "PGPORT": str(target.port or 5432),
               "PGUSER": unquote(target.username or ""), "PGCONNECT_TIMEOUT": "15"}
        if target.password:
            env["PGPASSWORD"] = unquote(target.password)
        return await self._run(tool, [self.tools[tool], "--no-password", *options], env=env, data=data)

    async def dump(self, name):
        archive = await self._postgres("pg_dump", "--format=custom", "--no-owner", "--dbname", name)
        assert archive.startswith(b"PGDMP")
        return archive

    async def restore(self, archive):
        name = f"launch_buyer_{uuid4().hex}_test"
        await self.owner.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
        self.databases.append(name)
        self.owned_oids[name] = await self.owner.fetchval("SELECT oid FROM pg_database WHERE datname=$1", name)
        assert self.owned_oids[name]
        await self._postgres("pg_restore", "--exit-on-error", "--single-transaction", "--no-owner", "--dbname", name,
                             data=archive)
        return name

    async def move(self, name):
        """Dump one stage's database, restore it as a new one and compare everything stored."""
        before = await _contents(self.url(name))
        archive = await self.dump(name)
        restored = await self.restore(archive)
        after = await _contents(self.url(restored))
        assert [table for table in before if before[table] != after.get(table)] == [] and before.keys() == after.keys()
        self.restores.append({"tables": len(before) - 2, "policies": len(before["policies"]),
                              "rows": sum(v[3] for k, v in before.items() if k.startswith("public.")),
                              "bytes": len(archive)})
        return restored

    async def stage(self, phase, name, people=()):
        env = _stage_environment(self.url(name), self.signing_secret, self.folder)
        output = await self._run(phase, [sys.executable, "-m", "tests.integration.test_appsumo_restore", phase],
                                 env=env, data=json.dumps(list(people)).encode())
        lines = [line[len(RESULT):] for line in output.decode().splitlines() if line.startswith(RESULT)]
        assert len(lines) == 1
        result = json.loads(lines[0])
        assert not await self._grantees(), "A finished stage left its role behind"
        self.summaries.append(result["summary"])
        return result["people"]

    async def __aexit__(self, *_):
        problems = []
        try:
            # A sibling run can create roles with the same prefix at any time.
            # Collect grants before dropping the copies removes those references.
            try:
                self.owned_roles.update(await self._grantees())
            except asyncpg.PostgresError as exc:
                problems.append(type(exc).__name__)
            for name in reversed(self.databases):
                try:
                    oid = await self.owner.fetchval("SELECT oid FROM pg_database WHERE datname=$1", name)
                    if not oid or oid != self.owned_oids.get(name):
                        problems.append("database identity changed")
                        continue
                    await self.owner.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
                except asyncpg.PostgresError as exc:
                    problems.append(type(exc).__name__)
            for role, oid in self.owned_roles:
                try:
                    if not await self.owner.fetchval(
                            """SELECT 1 FROM pg_roles WHERE rolname=$1 AND oid=$2 AND
                               NOT (rolsuper OR rolbypassrls OR rolcanlogin)""", role, oid):
                        problems.append("role identity changed")
                        continue
                    await self.owner.execute(f'DROP ROLE "{role}"')
                except asyncpg.PostgresError as exc:
                    problems.append(type(exc).__name__)
        finally:
            await self.owner.close()
        assert not problems, f"Could not remove every copy or role ({problems})"


def _system_environment():
    """What a process needs to start here. Leaves out every service setting and credential."""
    keep = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "VIRTUAL_ENV", "PYTHONPATH",
            "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONNOUSERSITE"}
    return {name: value for name, value in os.environ.items() if name.upper() in keep}


def _stage_environment(dsn, signing_secret, folder):
    return {
        **_system_environment(), "PYTHONUTF8": "1", "GC_FREEZE_STARTUP_HEAP": "0", "ENVIRONMENT": "test",
        "JWT_SECRET": signing_secret, "LOCAL_RECORDINGS_DIR": str(folder),
        "DATABASE_URL": dsn, "TEST_DATABASE_URL": dsn, "TEST_BUYER_DATABASE_URL": dsn, "MIGRATION_DATABASE_URL": dsn,
        "CORS_ORIGINS": json.dumps([FRONTEND]), "FRONTEND_URL": FRONTEND, "API_BASE_URL": API,
        "SESSION_COOKIE_SECURE": "true", "AUTH_COOKIE_SAMESITE": "lax", "AUTH_TURNSTILE_REQUIRED": "false",
        "APPSUMO_ENABLED": "true", "APPSUMO_INTAKE_ENABLED": "true",
        "APPSUMO_CODE_REDEMPTION_ENABLED": "true", "APPSUMO_PRODUCT_ID": "39",
        "CAMPAIGN_KNOWLEDGE_ENABLED": "true", "CONTACT_PERMISSION_REQUIRED": "true",
        "PG_ADAPTER_REUSE_CONNECTIONS": "false",
    }


# ── One stage, in its own process ───────────────────────────────────────────

def _loopback_only(event, args):
    if event in {"socket.connect", "socket.sendto"}:
        address = args[1]
    elif event in {"socket.getaddrinfo", "socket.gethostbyname"}:
        address = args[:1]
    else:
        return
    host = address[0] if isinstance(address, tuple) else address
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise RuntimeError("Unexpected network connection in a local restore test")


@asynccontextmanager
async def _restored_app(people):
    """The application over a restored database: new pool, empty cache, restricted role."""
    from app.api.v1 import dependencies
    from app.core import container, db, postgres_adapter
    from app.core.postgres_adapter import Client
    from app.main import app

    assert not app.dependency_overrides
    dsn = _target()
    owner = await asyncpg.connect(dsn, timeout=15, command_timeout=60)
    role, created, pool, cache = "restored_http_" + uuid4().hex, False, None, FakeRedis(decode_responses=True)
    try:
        assert await cache.dbsize() == 0
        assert await owner.fetchval("SELECT count(*) FROM tenants") == len(people)
        await owner.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        created = True
        await owner.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await owner.execute(f'GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO "{role}"')
        await owner.execute(f'GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}"')
        operations = contract(appsumo=True)["tables"]
        for row in await owner.fetch(APPSUMO_TABLES):
            name = row["relname"]
            await owner.execute(f'REVOKE ALL ON public."{name}" FROM "{role}"')
            if name in operations:
                await owner.execute(f'GRANT {",".join(operations[name]["operations"])} ON public."{name}" TO "{role}"')

        async def setup(conn):
            await conn.execute(f'SET ROLE "{role}"')

        pool = await asyncpg.create_pool(dsn, init=db._register_jsonb_codecs, setup=setup,
                                         min_size=1, max_size=5, command_timeout=30)
        await _check_row_policies(pool, role, people)
        postgres_adapter._DATABASE_URL = dsn + "?role=" + role
        local = container.ServiceContainer()
        local._db_pool, local._db_client, local._redis = pool, Client(pool), cache
        await local._initialize_queue_service()
        local._initialized = True
        container._container, db._pool, db._read_pool = local, pool, None
        yield SimpleNamespace(conn=owner, app=app, cache=cache, contacts=[])
    finally:
        try:
            if dependencies._audit_logger_service:
                await asyncio.wait_for(dependencies._audit_logger_service.aclose(), 30)
            await cache.aclose()
            if pool:
                await asyncio.wait_for(pool.close(), 30)
        finally:
            try:
                if created:
                    await owner.execute(f'DROP OWNED BY "{role}"')
                    await owner.execute(f'DROP ROLE "{role}"')
            finally:
                await owner.close()


async def _check_row_policies(pool, role, people):
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT current_user") == role
        assert not await conn.fetchval(
            "SELECT rolsuper OR rolbypassrls OR rolcanlogin FROM pg_roles WHERE rolname=current_user")
        for table, right in (("appsumo_tiers", "INSERT"), ("tenant_supplier_charges", "INSERT"),
                             ("appsumo_events", "UPDATE"), ("appsumo_licenses", "DELETE")):
            assert not await conn.fetchval("SELECT has_table_privilege($1::text,$2::text)", "public." + table, right)
        flags = "SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE oid=$1::text::regclass"
        # The workspace directory is shared by the service. It has no row policy, unlike the tables below.
        assert tuple(await conn.fetchrow(flags, "public.tenants")) == (False, False)
        assert await conn.fetchval("SELECT count(*) FROM tenants") == len(people)
        for table in WORKSPACE_TABLES:
            assert tuple(await conn.fetchrow(flags, "public." + table)) == (True, True)
            assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0
            for index, person in enumerate(people):
                async with conn.transaction():
                    await conn.execute("SELECT set_config('app.current_tenant_id',$1,true)", person["tenant"])
                    owners = [str(row["tenant_id"]) for row in await conn.fetch(f"SELECT tenant_id FROM {table}")]
                    assert owners == [person["tenant"]] * (0 if table == "billing_ledger" and index else 1)
                assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0


async def _ask(http, path, expected, body=None):
    route = path if path.startswith("/") else "/api/v1/" + path
    reply = await (http.get(route) if body is None else http.post(route, json=body))
    if reply.status_code != expected:
        raise UnexpectedStatus(f"expected {expected}, got {reply.status_code}")
    return reply


async def _activate(shop, http, index):
    from app.api.v1.endpoints.ai_options import _english_google_voices

    account = await _signup(shop, http, f"Restore studio {index + 1}")
    raw = codes.generate(39, "sample-1", 1)
    person = {"email": account.email, "phrase": account.phrase, "user": str(account.user),
              "tenant": str(account.tenant), "code": raw.decode().strip().split(",")[-1]}
    async with shop.conn.transaction():
        await shop.conn.execute("SET LOCAL app.bypass_rls='on'")
        assert await codes.load_batch(shop.conn, codes.parse_csv(raw)) == 1
    workspace = {"tenant_id": person["tenant"]}
    await _ask(http, BASE + "/code", 200, {**workspace, "redemption_code": person["code"]})
    claimed = await _ask(http, BASE + "/claim", 200, {**workspace, "version": "sample-1"})
    assert claimed.json() == {"result": "bound"}
    saved = (await _ask(http, "campaigns/", 200, {
        "name": f"Restored support {index + 1}", "persona_type": "customer_support", "agent_names": ["Sam"],
        "company_name": "Example Store", "knowledge_driven": True, "tts_provider": "google",
        "voice_id": _english_google_voices()[0].id, "pipeline_mode": "cascaded",
        "system_prompt": "Ask for the preferred day."})).json()["campaign"]
    person.update(campaign=saved["id"], campaign_name=saved["name"])
    if index == 0:
        await shop.conn.execute(
            "INSERT INTO billing_ledger(tenant_id,kind,minutes_delta) VALUES($1,'topup',3)", account.tenant)
    return person


async def _sign_in(http, person):
    await _ask(http, "auth/me", 401)
    await _ask(http, "auth/login", 200, {"email": person["email"], "password": person["phrase"]})
    assert {cookie.name for cookie in http.cookies.jar} >= {"talky_at", "talky_rt", "talky_sid"}


async def _check_workspace(http, person, other, *, restored):
    me = (await _ask(http, "auth/me", 200)).json()
    assert me["id"] == person["user"] and me["role"] == "tenant_admin"
    await _ask(http, "admin/tenants", 403)
    await _ask(http, "admin/billing/appsumo/" + person["tenant"], 403)
    own = (await _ask(http, "campaigns/" + person["campaign"], 200)).json()["campaign"]
    assert own["id"] == person["campaign"] and own["name"] == person["campaign_name"]
    await _ask(http, "campaigns/" + other["campaign"], 404)
    listed = await _ask(http, "campaigns/", 200)
    assert person["campaign"] in listed.text and other["campaign"] not in listed.text
    assert (await _ask(http, "ai-options/config", 200)).json()["tts_voice_id"]
    if restored:
        for used in (person["code"], other["code"]):
            refused = await _ask(http, BASE + "/code", 409, {"tenant_id": person["tenant"], "redemption_code": used})
            assert refused.json()["error"]["code"] == "invalid_code" and used not in refused.text
        foreign = await _ask(http, BASE + "/resume", 403, {"tenant_id": other["tenant"]})
        assert foreign.json()["error"]["code"] == "workspace_changed"


async def _check_balance(http, person, other, status, included, purchased):
    """The license page and the balance that call admission reads must agree."""
    reply = await _ask(http, BASE, 200)
    view = reply.json()
    assert "no-store" in reply.headers["cache-control"] and other["tenant"] not in reply.text
    assert view["tenant_id"] == person["tenant"] and view["owner"] and view["status"] == status
    assert view["pending"] is None and view["pending_problem"] is None
    if status == "none":
        assert view["usage"] is None and view["current"] is None
    else:
        assert view["usage"] == {"used_minutes": 0, "included_minutes_left": included,
                                 "purchased_minutes_left": purchased, "remaining_minutes": included + purchased}
        assert (view["current"] or {}).get("minutes") == (included or None)
    balance = (await _ask(http, "billing/topups/balance", 200)).json()
    assert balance["allocated"] == balance["remaining_minutes"] == included + purchased
    assert balance["purchased_minutes"] == balance["topup_minutes_left"] == purchased
    assert balance["used_minutes"] == 0 and not balance["unlimited"]
    # No such campaign, so nothing can dial. A paused workspace is refused before the lookup.
    started = await _ask(http, f"campaigns/{uuid4()}/start", 403 if status == "paused" else 404, {})
    assert ("license_revoked" in started.text) == (status == "paused")


async def _withdraw_first(shop, people):
    batch = codes.parse_csv(f"{codes.HEADER}\n39,sample-1,{people[0]['code']}\n".encode("ascii"))
    for expected in (1, 0):
        async with shop.conn.transaction():
            await shop.conn.execute("SET LOCAL app.bypass_rls='on'")
            assert await codes.revoke_batch(shop.conn, batch) == expected


async def _resume_first(shop, first, second, people):
    own = {"tenant_id": people[0]["tenant"]}
    async with _browser(shop, 153) as stranger:
        assert (await stranger.post(BASE + "/resume", json=own)).status_code == 401
    refused = await _ask(second, BASE + "/resume", 403, own)
    assert refused.json()["error"]["code"] == "workspace_changed"
    refused = await _ask(second, BASE + "/resume", 409, {"tenant_id": people[1]["tenant"]})
    assert refused.json()["error"]["code"] == "no_paused_license"
    for expected in ("resumed", "unchanged"):
        assert (await _ask(first, BASE + "/resume", 200, own)).json() == {"result": expected}


async def _check_records(shop, people, *, withdrawn, resumed):
    kinds = {row["event_kind"]: row["n"] for row in await shop.conn.fetch(
        "SELECT event_kind,count(*) AS n FROM appsumo_events GROUP BY 1")}
    assert kinds == {"activate": 2, "bind": 2, **({"deactivate": 1} if withdrawn else {}),
                     **({"resume": 1} if resumed else {})}
    licenses = {str(row["tenant_id"]): row["state"] for row in await shop.conn.fetch(
        "SELECT tenant_id,state FROM appsumo_licenses")}
    assert licenses == {people[0]["tenant"]: "deactivated" if withdrawn else "active", people[1]["tenant"]: "active"}
    ledger = await shop.conn.fetch("SELECT tenant_id,kind,minutes_delta FROM billing_ledger")
    assert [tuple(row) for row in ledger] == [(UUID(people[0]["tenant"]), "topup", 3)]
    for table in NEVER_USED:
        assert not await shop.conn.fetchval(f"SELECT EXISTS(SELECT 1 FROM {table})"), table
    assert not shop.contacts


async def _exercise(shop, phase, people):
    from app.core.config import get_settings

    settings = get_settings()
    assert settings.appsumo_enabled and settings.appsumo_code_redemption_enabled
    requests = []

    async def record(response):
        requests.append(response.status_code)

    restored = phase != "activate"
    withdrawn, resumed = phase in {"resume", "reopen"}, phase == "reopen"
    async with _browser(shop, 151) as first, _browser(shop, 152) as second:
        clients = (first, second)
        for index, http in enumerate(clients):
            http.event_hooks["response"].append(record)
            if restored:
                await _sign_in(http, people[index])
            else:
                people.append(await _activate(shop, http, index))

        async def balances():
            status = "none" if resumed else "paused" if withdrawn else "active"
            await _check_balance(first, people[0], people[1], status, 0 if withdrawn else 10, 3)
            await _check_balance(second, people[1], people[0], "active", 10, 0)

        for index, http in enumerate(clients):
            await _check_workspace(http, people[index], people[1 - index], restored=restored)
        await balances()
        if phase == "withdraw":
            await _withdraw_first(shop, people)
            withdrawn = True
            await balances()
        if phase == "resume":
            await _resume_first(shop, first, second, people)
            resumed = True
            await balances()
    await _check_records(shop, people, withdrawn=withdrawn, resumed=resumed)
    return {"phase": phase, "requests": len(requests), "sign_ins": 2 if restored else 0}


async def _stage(phase, people):
    if phase == "activate":
        with pytest.MonkeyPatch.context() as patch:
            async with asynccontextmanager(buyers.__wrapped__)(patch, Path(os.environ["LOCAL_RECORDINGS_DIR"])) as shop:
                return await _exercise(shop, phase, people)
    async with _restored_app(people) as shop:
        return await _exercise(shop, phase, people)


def _main():
    phase, people = sys.argv[1], json.load(sys.stdin)
    assert phase in {"activate", "withdraw", "resume", "reopen"}
    sys.addaudithook(_loopback_only)
    try:
        summary = asyncio.run(_stage(phase, people))
    except BaseException as exc:
        frames = [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in traceback.extract_tb(exc.__traceback__)]
        kind = type(exc).__name__ + (f" ({exc})" if isinstance(exc, UnexpectedStatus) else "")
        print(FAILURE + f"{kind} at " + " > ".join(frames[-4:]), file=sys.stderr, flush=True)
        raise SystemExit(11) from None
    print(RESULT + json.dumps({"summary": summary, "people": people}), flush=True)


# ── The tests ───────────────────────────────────────────────────────────────

async def _leftovers(dsn, rehearsal):
    conn = await asyncpg.connect(dsn, timeout=15)
    try:
        databases = await conn.fetch("SELECT datname FROM pg_database WHERE datname=ANY($1::text[])",
                                     rehearsal.databases)
        roles = {r["rolname"] for r in await conn.fetch("SELECT rolname FROM pg_roles")
                 if TEMPORARY_ROLE.fullmatch(r["rolname"])}
        return [r["datname"] for r in databases], sorted(roles & {name for name, _ in rehearsal.owned_roles})
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_two_buyers_recover_after_activation_withdrawal_and_resumption(tmp_path):
    dsn = _target()
    untouched = await _contents(dsn)
    async with Rehearsal(dsn, tmp_path) as rehearsal:
        database = await rehearsal.restore(rehearsal.empty)
        people = await rehearsal.stage("activate", database)
        for phase in ("withdraw", "resume", "reopen"):
            database = await rehearsal.move(database)
            assert await rehearsal.stage(phase, database, people) == people
    assert len(rehearsal.restores) == 3 and sum(s["sign_ins"] for s in rehearsal.summaries) == 6
    assert len(rehearsal.databases) == 4 and await _leftovers(dsn, rehearsal) == ([], [])
    assert await _contents(dsn) == untouched
    print(json.dumps({"stages": rehearsal.summaries, "restores": rehearsal.restores}))


@pytest.mark.asyncio
async def test_a_failed_or_killed_stage_leaves_no_database_or_role(tmp_path):
    dsn = _target()
    untouched = await _contents(dsn)
    rehearsal = Rehearsal(dsn, tmp_path)
    abandoned = "restored_http_" + uuid4().hex
    with pytest.raises(StageFailed, match="^withdraw failed with exit code 11 AssertionError at ") as failure:
        async with rehearsal:
            database = await rehearsal.restore(rehearsal.empty)
            # What a killed process leaves: a role with rights and an open connection.
            conn = await asyncpg.connect(rehearsal.url(database), timeout=15)
            await conn.execute(f'CREATE ROLE "{abandoned}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
            await conn.execute(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{abandoned}"')
            # The empty copy holds no such buyers, so the stage must stop.
            buyer = dict.fromkeys(("email", "phrase", "user", "tenant", "code", "campaign"), "synthetic-value")
            await rehearsal.stage("withdraw", database, [buyer, buyer])
    assert "synthetic-value" not in str(failure.value)
    assert abandoned not in rehearsal.first_roles and len(rehearsal.databases) == 1
    assert {name for name, _ in rehearsal.owned_roles} == {abandoned}
    assert await _leftovers(dsn, rehearsal) == ([], [])
    assert await _contents(dsn) == untouched
    conn.terminate()


if __name__ == "__main__":
    _main()
