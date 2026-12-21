"""Proposal application is atomic and scoped to the signed-in principal."""
import asyncio
from types import SimpleNamespace

from fakeredis.aioredis import FakeRedis
import pytest

from app.core import container
from app.infrastructure.assistant import proposals


async def store():
    return await proposals.async_store_proposal(
        tool="create_campaign", args={"confirm": True, "name": "Example"},
        result={"changes": ["preview"]}, tenant_id="tenant", actor_user_id="actor",
    )


@pytest.mark.asyncio
async def test_apply_is_atomic_and_wrong_principal_cannot_consume(monkeypatch):
    monkeypatch.setenv("ASSISTANT_PROPOSALS_BACKEND", "redis")
    async with FakeRedis() as client:
        monkeypatch.setattr(container, "get_container", lambda: SimpleNamespace(redis=client))
        proposal = await store()
        pid = proposal["proposal_id"]
        assert pid not in proposals._PENDING
        location, = await client.keys("assistant:proposal:*")
        assert 0 < await client.ttl(location) <= 1800
        assert await proposals.async_pop_proposal(pid, "other", "actor") is None
        assert not await proposals.async_clear_proposal(pid, "tenant", "other")
        results = await asyncio.gather(*(
            proposals.async_pop_proposal(pid, "tenant", "actor") for _ in range(10)
        ))
        assert results.count(proposal) == 1
        assert results.count(None) == 9
        assert proposal["args"] == {"name": "Example"}


@pytest.mark.asyncio
async def test_redis_outage_does_not_publish_locally(monkeypatch):
    monkeypatch.setenv("ASSISTANT_PROPOSALS_BACKEND", "redis")
    monkeypatch.setattr(container, "get_container", lambda: SimpleNamespace(redis=None))
    with pytest.raises(RuntimeError):
        await store()


@pytest.mark.asyncio
async def test_default_proposals_still_use_local_store(monkeypatch):
    monkeypatch.delenv("ASSISTANT_PROPOSALS_BACKEND", raising=False)
    proposal = await store()
    assert proposals.get_proposal(proposal["proposal_id"], "tenant", "actor") == proposal
    assert await proposals.async_clear_proposal(proposal["proposal_id"], "tenant", "actor")
