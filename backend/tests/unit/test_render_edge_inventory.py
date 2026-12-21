"""Only reviewed sources and reconciled assignments reach OpenSIPS."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4
from unittest.mock import AsyncMock, Mock

import pytest

from scripts.render_edge_inventory import publish, render
from scripts import render_edge_inventory as inventory_source


def sample(login):
    return dict(id=str(uuid4()), tenant_id=str(uuid4()), trunk_name="example",
                sip_domain="sip.example.com", port=5060, transport="tcp",
                auth_username=login, auth_password_encrypted="x",
                metadata={"register": True}, is_active=True, deleted_at=None)


def inventory(rows, decrypt, mode="edge"):
    routes = [SimpleNamespace(trunk_id=row["id"], tenant_id=row["tenant_id"],
                              account=row["auth_username"], did=row["auth_username"])
              for row in rows]
    return render(rows, routes, {"sip.example.com": ["192.0.2.55"]},
                  ["10.10.1.21", "10.10.1.22", "10.10.1.20"], "192.0.2.20", decrypt, mode)


def test_stable_inventory_ignores_deleted_and_inactive(tmp_path, capsys):
    # Keep inactive account digits out of unrelated random fields.
    material = uuid4().hex.replace("1", "x") + ":x"
    decrypt = Mock(return_value=material)
    rows = [sample("1001"), sample("1002"), dict(sample("1003"), is_active=False),
            dict(sample("1004"), deleted_at="yesterday")]
    for i, row in enumerate(rows, 1):
        row["id"] = str(UUID(int=i))
    tables = inventory(rows, decrypt)
    assert decrypt.call_count == 2
    assert tables == inventory(list(reversed(rows)), decrypt)
    assert tables["registrant"].count(b"lines/1") == 2
    assert b"1003" not in tables["registrant"] and b"1004" not in tables["address"]
    assert tables["address"].count(b"carrier-") == 3
    assert material.replace(":", r"\:").encode() in tables["registrant"]
    assert not publish(tmp_path / "missing", tables, True)
    assert not (tmp_path / "missing").exists()
    assert not capsys.readouterr().out


def test_through_mode_never_decrypts():
    decrypt = Mock(side_effect=AssertionError)
    tables = inventory([sample("1001")], decrypt, "asterisk")
    assert len(tables["registrant"].splitlines()) == 1
    decrypt.assert_not_called()


def test_did_and_extension_route_to_the_verified_account():
    row = sample("1001")
    for did, patterns in [("ext:1001", {"1001"}), ("+15550100100", {"1001", "+15550100100"})]:
        route = SimpleNamespace(trunk_id=row["id"], tenant_id=row["tenant_id"], account="1001", did=did)
        result = render([row], [route], {"sip.example.com": ["192.0.2.55"]},
                        ["10.10.1.21", "10.10.1.22", "10.10.1.20"], "192.0.2.20", lambda _: "x")
        lines = result["address"].decode().splitlines()
        self_route = "carrier-" + row["id"] + "@1001"
        assert {r.split(":")[6] for r in lines if r.endswith(self_route)} == patterns
        assert "ext:" not in result["address"].decode()


@pytest.mark.asyncio
async def test_soft_deletions_and_mismatched_tenants_are_excluded(monkeypatch):
    chosen, removed, changed = [sample(str(num)) for num in (1001, 1002, 1003)]
    rows = [chosen, removed, changed]
    monkeypatch.setattr(inventory_source.reconcile, "fetch_reconciliation_rows", AsyncMock(return_value=rows))
    pool = Mock()
    pool.fetch = AsyncMock(side_effect=AssertionError("unscoped row check"))
    sessions = {}

    @asynccontextmanager
    async def scoped(source, tenant):
        assert source is pool and tenant not in sessions
        session = Mock()
        session.fetch = AsyncMock(return_value=[
            item for item in (chosen, dict(changed, tenant_id=chosen["tenant_id"]))
            if item["tenant_id"] == tenant
        ])
        sessions[tenant] = session
        yield session

    monkeypatch.setattr(inventory_source.reconcile, "acquire_with_tenant", scoped)
    assert await inventory_source.current_rows(pool) == [chosen]
    assert set(sessions) == {item["tenant_id"] for item in rows}
    requested = []
    for tenant, session in sessions.items():
        session.fetch.assert_awaited_once()
        sql, tenants, ids = session.fetch.await_args.args
        assert "t.tenant_id = requested.tenant_id" in sql and "t.deleted_at IS NULL" in sql
        assert "t.id = requested.id" in sql and "t.is_active = TRUE" in sql
        assert set(tenants) == {tenant}
        requested.extend(zip(tenants, ids))
    assert requested == [(r["tenant_id"], r["id"]) for r in rows]
    pool.fetch.assert_not_called()


def test_rejects_conflicting_or_malformed_lines():
    with pytest.raises(ValueError):
        inventory([sample("1001"), sample("1001")], lambda _: "x")
    with pytest.raises(ValueError):
        inventory([sample("1001")], lambda _: "bad\nrow")


@pytest.mark.skipif(__import__("os").name == "nt", reason="requires POSIX permissions")
def test_check_detects_drift(tmp_path):
    directory = tmp_path / "tables"
    tables = inventory([sample("1001")], lambda _: "x")
    assert publish(directory, tables, False)
    assert publish(directory, tables, True)
    assert (directory / "registrant").stat().st_mode & 0o077 == 0
    (directory / "address").write_bytes(b"")
    assert not publish(directory, tables, True)
