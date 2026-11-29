import re
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.security import sessions
from app.core.security.principal import PrincipalUnavailable, load_session_principal


def test_user_profiles_schema_excludes_the_legacy_admin_role():
    schema = (Path(__file__).resolve().parents[2] / "database" / "complete_schema.sql").read_text(encoding="utf-8")
    allowed = re.search(r"CONSTRAINT chk_user_profiles_role_valid CHECK \(role IN \(([^)]+)\)\)", schema)
    assert allowed is not None
    roles = re.findall(r"'([^']+)'", allowed.group(1))
    assert "platform_admin" in roles
    assert "super_admin" not in roles


@pytest.mark.parametrize(("profile_role", "membership_role", "status", "reason"), [
    ("user", "unknown_role", "active", "membership_role_unavailable"),
    ("user", "super_admin", "active", "membership_role_unavailable"),
    ("unknown_role", None, None, "membership_required"),
    ("super_admin", None, None, "membership_required"),
])
async def test_session_loader_refuses_an_unrecognised_effective_role(
    monkeypatch, profile_role, membership_role, status, reason,
):
    user_id, tenant_id, session_id = (str(uuid4()) for _ in range(3))
    monkeypatch.setattr(sessions, "get_session_by_id", AsyncMock(return_value={"id": session_id}))
    conn = AsyncMock()
    conn.fetchrow.return_value = {
        "id": user_id, "tenant_id": tenant_id, "is_active": True, "is_verified": True,
        "profile_role": profile_role, "membership_status": status, "membership_role": membership_role,
    }
    with pytest.raises(PrincipalUnavailable) as refused:
        await load_session_principal(conn, {"sub": user_id, "sid": session_id, "tenant_id": tenant_id})
    assert refused.value.code == reason
