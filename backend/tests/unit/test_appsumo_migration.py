"""The launch extension is append-only, empty by default and outside the historic release."""
import importlib
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

REVISION = "0111_appsumo_licenses"
HEAD = "0112_tenant_secret_rotation"
SCRIPTS = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "Alembic"))


def test_launch_uses_one_revision_after_privacy_notice():
    assert SCRIPTS.get_heads() == [HEAD]
    assert SCRIPTS.get_revision(HEAD).down_revision == REVISION
    assert SCRIPTS.get_revision(REVISION).down_revision == "0110_privacy_notice"


def test_catalog_starts_empty_and_license_history_survives_rollback(monkeypatch):
    migration = importlib.import_module(f"Alembic.versions.{REVISION}")
    sql = []
    monkeypatch.setattr(migration.op, "execute", lambda stmt: sql.append(" ".join(stmt.split())))
    migration.upgrade()
    joined = " ".join(sql).lower()
    assert "insert into public.plans " not in joined
    assert "insert into public.appsumo_tiers " not in joined
    for name in ("tiers", "licenses", "license_refs", "events", "claims", "oauth_states",
                 "signouts", "logout_receipts"):
        assert f"alter table public.appsumo_{name} force row level security" in joined
    with pytest.raises(RuntimeError, match="forward migration"):
        migration.downgrade()
