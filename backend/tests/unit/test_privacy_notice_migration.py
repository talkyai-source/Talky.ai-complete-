"""A privacy notice dismissal and its email delivery each belong to a person and a policy version."""
import importlib
import re
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

REVISION = "0110_privacy_notice"
PARENT = "0109_plan_retention_line"
TABLES = ("privacy_notice_dismissals", "privacy_notice_emails")
SCRIPTS = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "Alembic"))


def test_privacy_notice_follows_the_plan_retention_line_before_deal_licenses():
    assert SCRIPTS.get_heads() == ["0112_tenant_secret_rotation"]
    assert SCRIPTS.get_revision("0111_appsumo_licenses").down_revision == REVISION
    revision = SCRIPTS.get_revision(REVISION)
    assert len(revision.revision) <= 32
    assert revision.down_revision == PARENT


@pytest.fixture
def statements(monkeypatch):
    migration = importlib.import_module(f"Alembic.versions.{REVISION}")
    sql = []
    monkeypatch.setattr(migration.op, "execute", lambda statement: sql.append(" ".join(str(statement).split())))
    migration.upgrade()
    return sql


def test_upgrade_creates_only_the_two_person_tables(statements):
    assert statements[0] == "SET LOCAL lock_timeout='5s'"
    creates = [s for s in statements if s.startswith("CREATE TABLE ")]
    assert len(creates) == len(TABLES)
    assert not re.search(r"\b(?:GRANT|POLICY)\b|ROW LEVEL SECURITY", "\n".join(statements), re.I)
    for table in TABLES:
        create, = [s for s in creates if s.startswith(f"CREATE TABLE IF NOT EXISTS public.{table} (")]
        assert "tenant_id" not in create.lower()
        assert not re.search(r"\b(?:email|address|email_address|recipient_email)\b", create, re.I)
        assert "id UUID PRIMARY KEY DEFAULT gen_random_uuid()" in create
        assert re.search(r"user_id UUID NOT NULL REFERENCES (?:public\.)?user_profiles\s*\(id\) ON DELETE CASCADE", create)
        assert "policy_version TEXT NOT NULL" in create
        assert "CHECK (policy_version ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$')" in create
        assert f"CONSTRAINT {table}_user_version UNIQUE (user_id, policy_version)" in create


def test_dismissal_timestamp_and_email_ledger_contract(statements):
    dismissal, = [s for s in statements if "CREATE TABLE IF NOT EXISTS public.privacy_notice_dismissals" in s]
    assert "dismissed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in dismissal
    ledger, = [s for s in statements if "CREATE TABLE IF NOT EXISTS public.privacy_notice_emails" in s]
    assert "outcome TEXT NOT NULL" in ledger
    assert "CHECK (outcome IN ('sent', 'failed', 'skipped'))" in ledger
    assert "sent_at TIMESTAMPTZ," in ledger
    assert "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in ledger
    assert "CHECK ((outcome = 'sent') = (sent_at IS NOT NULL))" in ledger
