"""A random recovery code may hold a hyphen of its own. It must still work, typed as it was shown."""
from uuid import uuid4

import pytest

from app.core.security import recovery

USER = str(uuid4())
CODES = ["AbCdEfGhIjKlMnOp", "Ab-dEfGhIjKlMnOp", "AbCdEfG-IjKlMnOp", "AbCdEfGh-jKlMnOp", "-bCdEfGhIjKlMn--", "Ab_dEfGh_jKlMnO_"]


class Table:
    """The recovery_codes rows of one user."""

    def __init__(self, hashes):
        self.rows = {digest: {"id": uuid4(), "used": False} for digest in hashes}

    async def fetchrow(self, sql, user, hashes):
        assert user == USER and "used      = FALSE" in sql
        return next(({"id": row["id"]} for digest, row in self.rows.items() if digest in hashes and not row["used"]), None)

    async def execute(self, sql, now, row_id):
        for row in self.rows.values():
            if str(row["id"]) == str(row_id) and not row["used"]:
                row["used"] = True
                return "UPDATE 1"
        return "UPDATE 0"

    async def executemany(self, sql, rows):
        for _, digest, *_ in rows:
            self.rows[digest] = {"id": uuid4(), "used": False}


@pytest.fixture(params=["stored now", "stored before the fix"])
async def table(request):
    if request.param == "stored now":
        table = Table([])
        await recovery.store_recovery_codes(table, USER, CODES)
        return table
    return Table([recovery._sha256(code) for code in CODES])  # hashed with their own hyphens


@pytest.mark.parametrize("code", CODES)
@pytest.mark.parametrize("typed", [lambda shown: shown, lambda shown: f"  {shown} ", lambda shown: shown.replace("-", " - ")])
async def test_every_shown_code_works_once(table, code, typed):
    shown = recovery.format_recovery_code(code)
    found = await recovery.verify_recovery_code_returning_id(table, USER, typed(shown))
    assert found is not None, shown
    assert await recovery.verify_and_consume_recovery_code(table, USER, typed(shown)) is True
    assert await recovery.verify_and_consume_recovery_code(table, USER, typed(shown)) is False


@pytest.mark.parametrize("wrong", ["", " ", "-", "AbCdEfGh-IjKlMnOq", "AbCdEfGh", "abcdefgh-ijklmnop"])
async def test_a_wrong_code_is_still_refused(table, wrong):
    assert await recovery.verify_recovery_code_returning_id(table, USER, wrong) is None
    assert await recovery.verify_and_consume_recovery_code(table, USER, wrong) is False
