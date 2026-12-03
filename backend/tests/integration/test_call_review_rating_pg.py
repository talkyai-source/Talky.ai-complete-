"""Rating-only and full review saves through the HTTP API on loopback PostgreSQL."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.v1.dependencies import get_db_client
from app.api.v1.endpoints.conversation_reviews import router
from tests.helpers.support_db import support_db  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.fixture
async def review_api(support_db):  # noqa: F811
    db = support_db
    db.app.include_router(router, prefix="/api/v1")
    db.app.dependency_overrides[get_db_client] = lambda: SimpleNamespace(pool=db.pool)
    call_id = uuid4()
    campaign_id = await db.seed_campaign("a")
    await db.owner.execute(
        """INSERT INTO calls(id, tenant_id, campaign_id, phone_number, status)
           VALUES($1, $2, $3, '+15555550001', 'completed')""",
        call_id, db.tenants["a"], campaign_id,
    )
    return db.http, f"/calls/{call_id}/review"


async def test_rating_only_keeps_latest_details_and_put_can_clear_them(review_api):
    request, path = review_api
    first = await request("a_user", "PATCH", path, json={"rating": 5})
    assert first.status_code == 200, first.text
    assert first.json()["tags"] == [] and first.json()["comment"] is None

    # Another tab replaces the full review after the first tab loaded it.
    details = {"rating": 3, "tags": ["response_too_long"], "comment": "Shorten the introduction."}
    updated = await request("a_user", "PUT", path, json=details)
    assert updated.status_code == 200, updated.text
    for _ in range(2):
        thumb = await request("a_user", "PATCH", path, json={"rating": 2})
        assert thumb.status_code == 200, thumb.text
        review = thumb.json()
        assert review["id"] == first.json()["id"] and review["rating"] == 2
        assert review["tags"] == details["tags"] and review["comment"] == details["comment"]

    # Either writer may acquire the row first; only the full editor writes the details.
    details.update(tags=["good_conversation"], comment="The explanation worked well.")
    answers = await asyncio.gather(
        request("a_user", "PATCH", path, json={"rating": 5}),
        request("a_user", "PUT", path, json=details),
    )
    assert all(answer.status_code == 200 for answer in answers), [answer.text for answer in answers]
    latest = (await request("a_user", "GET", path)).json()
    assert latest["tags"] == details["tags"] and latest["comment"] == details["comment"]
    legacy = await request("a_user", "PUT", path, json={"rating": 1})
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["id"] == review["id"]
    assert legacy.json()["tags"] == [] and legacy.json()["comment"] is None


async def test_rating_only_validates_the_body_and_scopes_the_reviewer(review_api):
    request, path = review_api
    for body in ({"rating": 0}, {"rating": 6}, {"rating": 4, "tags": []}, {"rating": 4, "comment": None}):
        assert (await request("a_user", "PATCH", path, json=body)).status_code == 422
    assert (await request("a_readonly", "PATCH", path, json={"rating": 4})).status_code == 403
    assert (await request("b_user", "PATCH", path, json={"rating": 4})).status_code == 404
    assert (await request("a_user", "PATCH", path, json={"rating": 5})).status_code == 200
    assert (await request("a_colleague", "PATCH", path, json={"rating": 2})).status_code == 200
    assert (await request("a_user", "GET", path)).json()["rating"] == 5
    assert (await request("a_colleague", "GET", path)).json()["rating"] == 2
