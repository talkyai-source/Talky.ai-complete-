"""Exercise the privacy notice routes and both cascading foreign keys on loopback PostgreSQL."""
from types import SimpleNamespace

import pytest

from app.api.v1.dependencies import get_db_client
from app.api.v1.endpoints.auth import router as auth_router
from tests.helpers.support_db import support_db  # noqa: F401 - synthetic users and a restricted database role

pytestmark = pytest.mark.integration
DISMISS = "/auth/privacy-notice/dismiss"
FIRST_VERSION = "2026-12-23"
NEXT_VERSION = "2027-01-23"


@pytest.fixture
def notice_db(support_db):  # noqa: F811
    support_db.app.include_router(auth_router, prefix="/api/v1")
    support_db.app.dependency_overrides[get_db_client] = lambda: SimpleNamespace(pool=support_db.pool)
    return support_db


async def dismiss(db, person, version):
    response = await db.http(person, "POST", DISMISS, json={"policy_version": version})
    assert response.status_code == 200, response.text
    assert response.json()["policy_version"] == version
    return response.json()["dismissed_at"]


async def versions(db, person):
    response = await db.http(person, "GET", "/auth/me")
    assert response.status_code == 200, response.text
    return response.json()["privacy_notice_dismissed_versions"]


async def test_people_in_the_same_account_read_and_dismiss_independently(notice_db):
    db = notice_db
    first_time = await dismiss(db, "a_user", FIRST_VERSION)
    assert await versions(db, "a_colleague") == []
    await dismiss(db, "a_colleague", NEXT_VERSION)
    assert await versions(db, "a_user") == [FIRST_VERSION]
    assert await versions(db, "a_colleague") == [NEXT_VERSION]

    # Two people can dismiss the same version. A repeat preserves the first person's row.
    await dismiss(db, "a_colleague", FIRST_VERSION)
    assert await dismiss(db, "a_user", FIRST_VERSION) == first_time
    assert await versions(db, "a_user") == [FIRST_VERSION]
    assert sorted(await versions(db, "a_colleague")) == [FIRST_VERSION, NEXT_VERSION]
    assert await db.owner.fetchval(
        "SELECT count(*) FROM privacy_notice_dismissals WHERE user_id = ANY($1::uuid[])",
        [db.users["a_user"], db.users["a_colleague"]],
    ) == 3


async def test_hard_delete_cascades_both_tables_only_for_the_deleted_person(notice_db):
    db = notice_db
    first, second = db.users["a_user"], db.users["a_colleague"]
    for person in ("a_user", "a_colleague"):
        await dismiss(db, person, FIRST_VERSION)
        await db.owner.execute(
            "INSERT INTO privacy_notice_emails (user_id, policy_version, outcome, sent_at) "
            "VALUES ($1, $2, 'sent', now())", db.users[person], FIRST_VERSION,
        )

    async def counts(user_id):
        return tuple(await db.owner.fetchrow(
            "SELECT (SELECT count(*) FROM privacy_notice_dismissals WHERE user_id=$1), "
            "(SELECT count(*) FROM privacy_notice_emails WHERE user_id=$1)", user_id,
        ))

    assert await counts(first) == await counts(second) == (1, 1)
    assert await db.owner.fetchval("DELETE FROM user_profiles WHERE id=$1 RETURNING id", first) == first
    assert not await db.owner.fetchval("SELECT EXISTS(SELECT 1 FROM user_profiles WHERE id=$1)", first)
    assert await counts(first) == (0, 0)
    assert await counts(second) == (1, 1)
    assert await versions(db, "a_colleague") == [FIRST_VERSION]
