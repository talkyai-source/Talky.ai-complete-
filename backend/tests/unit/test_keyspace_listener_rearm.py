"""Exercise both transparent and explicit Redis subscriptions."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.domain.services import global_concurrency_listener as listener
from app.workers.voice_worker import VoicePipelineWorker


@pytest.mark.asyncio
async def test_transparent_resubscribe_rechecks_expiry_settings():
    stop = asyncio.Event()
    client, stream = Mock(), AsyncMock()
    client.pubsub.return_value = stream
    client.config_get = AsyncMock(side_effect=[
        {"notify-keyspace-events": "Ex"}, {"notify-keyspace-events": "Ex"},
        {"notify-keyspace-events": "K"},
    ])
    client.config_set = AsyncMock()

    async def messages():
        yield {"type": "psubscribe"}
        yield {"type": "psubscribe"}
        stop.set()

    stream.listen = messages
    await asyncio.wait_for(listener.keyspace_expiry_listener(client, stop_event=stop), 3)
    client.config_set.assert_awaited_once()
    assert set(client.config_set.await_args.args[-1]) == set("KEx")


@pytest.mark.asyncio
async def test_voice_worker_discards_failed_subscription(monkeypatch):
    worker = VoicePipelineWorker()
    first, second = AsyncMock(), AsyncMock()
    first.subscribe.side_effect = ConnectionError
    worker._redis = Mock()
    worker._redis.pubsub.side_effect = [first, second]
    worker.initialize = AsyncMock()
    worker.shutdown = AsyncMock()
    worker._heartbeat = AsyncMock()
    worker._handle_event = AsyncMock()

    async def messages():
        yield {"type": "message", "data": "{}"}
        worker.running = False

    second.listen = messages
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    await asyncio.wait_for(worker.run(), 3)
    first.aclose.assert_awaited_once()
    second.subscribe.assert_awaited_once_with(worker.CALL_CHANNEL)
    second.aclose.assert_awaited_once()
    worker._handle_event.assert_awaited_once_with({})
    worker.shutdown.assert_awaited_once()
