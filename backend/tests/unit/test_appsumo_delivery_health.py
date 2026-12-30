"""A refund AppSumo could not deliver must reach a person, not only the log."""
import json
import secrets
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis

from app.api.v1.endpoints import appsumo as routes
from app.core.operational_alerts import _sentences, _valid_detail
from app.domain.services.appsumo import delivery_health as health
from app.domain.services.appsumo.licenses import DealError
from scripts import healthwatch as watch
from scripts.healthwatch_appsumo import check_appsumo_deliveries
from tests.unit.test_appsumo_webhook import PATH, _payload, _post, _sign, site as site


def _connect(monkeypatch, **changes):
    values = {"APPSUMO_ENABLED": "true", "APPSUMO_PRODUCT_ID": "39", "APPSUMO_PRIVATE_KEY": secrets.token_urlsafe(32),
              "APPSUMO_CODE_REDEMPTION_ENABLED": "", **changes}
    for name, value in values.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def store(monkeypatch):
    server = FakeServer()
    redis = FakeRedis(server=server, decode_responses=True)
    monkeypatch.setattr(routes, "get_container", lambda: SimpleNamespace(redis=redis))
    _connect(monkeypatch)
    return server


async def _check(store):
    # The site fixture serves from its own event loop, so read with a fresh client.
    client = FakeRedis(server=store, decode_responses=True)
    result = (await check_appsumo_deliveries(client))["appsumo_events"]
    text = " ".join([str(await client.zrange(health.FAILED_KEY, 0, -1)), str(await client.keys("*"))])
    await client.aclose()
    return result, text


async def test_failed_refund_is_reported_until_the_same_message_succeeds(site, store):
    payload = _payload(event="deactivate")
    site.apply.side_effect = DealError("plan_conflict")
    assert _post(site, payload).status_code == 503
    assert _post(site, payload).status_code == 503
    result, stored = await _check(store)
    assert result == {"status": "alert", "failed": 1, "signature_refused": False, "settings_missing": False}
    assert payload["license_key"] not in stored
    site.apply.side_effect = None
    assert _post(site, {**payload, "event_timestamp": payload["event_timestamp"] + 9000}).status_code == 200
    assert (await _check(store))[0] == {"status": "ok", "failed": 0, "signature_refused": False, "settings_missing": False}


async def test_every_signed_failure_counts_once_including_rejected_and_unexpected_ones(site, store):
    assert _post(site, _payload(tier=0)).status_code == 400
    assert _post(site, _payload(subscription={})).status_code == 503
    site.apply.side_effect = RuntimeError("synthetic")
    assert _post(site, _payload(license_key=str(uuid4()))).status_code == 503
    assert (await _check(store))[0]["failed"] == 3


async def test_wrong_signing_key_is_reported_but_one_stray_request_is_not(site, store):
    raw = json.dumps(_payload()).encode()
    wrong = _sign(raw, secrets.token_urlsafe(32))
    for _ in range(health.REFUSED_ALERT_COUNT + 2):
        assert site.client.post(PATH, content=raw).status_code == 401
    assert (await _check(store))[0]["status"] == "ok"
    for count in range(1, health.REFUSED_ALERT_COUNT + 1):
        assert site.client.post(PATH, content=raw, headers=wrong).status_code == 401
        assert (await _check(store))[0]["signature_refused"] is (count == health.REFUSED_ALERT_COUNT)
    assert (await _check(store))[0] == {"status": "alert", "failed": 0, "signature_refused": True, "settings_missing": False}


async def test_a_missing_store_never_changes_the_answer_to_the_partner(site, monkeypatch):
    def unavailable():
        raise RuntimeError("no container")

    for container in (unavailable, lambda: SimpleNamespace(redis=None)):
        monkeypatch.setattr(routes, "get_container", container)
        assert _post(site, _payload()).status_code == 200
        site.apply.side_effect = DealError("plan_conflict")
        assert _post(site, _payload()).status_code == 503
        site.apply.side_effect = None


async def test_record_is_bounded_and_forgets_after_a_week(monkeypatch):
    redis = FakeRedis(decode_responses=True)
    monkeypatch.setattr(health, "KEEP_ENTRIES", 3)
    now = 1_800_000_000
    for step in range(5):
        monkeypatch.setattr(health.time, "time", lambda step=step: now + step)
        await health.note_failed(redis, health.body_mark(str(step).encode()))
    assert await redis.zcard(health.FAILED_KEY) == 3
    assert 0 < await redis.ttl(health.FAILED_KEY) <= health.KEEP_SECONDS
    monkeypatch.setattr(health.time, "time", lambda: now + 3 + health.KEEP_SECONDS)
    assert (await health.read_failures(redis))[0] == 2


@pytest.mark.parametrize("value", [None, "", "false", "0"])
async def test_no_check_and_no_alert_while_the_partner_is_not_connected(monkeypatch, value):
    monkeypatch.delenv("APPSUMO_ENABLED", raising=False)
    if value is not None:
        monkeypatch.setenv("APPSUMO_ENABLED", value)
    assert await check_appsumo_deliveries(None) == {}


async def test_unreadable_store_is_reported_as_unknown_not_as_healthy(monkeypatch):
    _connect(monkeypatch)
    assert (await check_appsumo_deliveries(None))["appsumo_events"]["status"] == "unavailable"


@pytest.mark.parametrize("changes,missing", [
    ({"APPSUMO_PRIVATE_KEY": " "}, True),
    ({"APPSUMO_PRODUCT_ID": ""}, True),
    ({"APPSUMO_PRIVATE_KEY": "", "APPSUMO_CODE_REDEMPTION_ENABLED": "true"}, False),
    ({"APPSUMO_PRODUCT_ID": "", "APPSUMO_CODE_REDEMPTION_ENABLED": "true"}, True),
])
async def test_a_connection_without_its_settings_is_reported(store, monkeypatch, changes, missing):
    """The API answers 503 to every message then, before anything can be counted."""
    _connect(monkeypatch, **changes)
    result, _ = await _check(store)
    assert result["status"] == ("alert" if missing else "ok")
    unreadable = (await check_appsumo_deliveries(None))["appsumo_events"]
    assert unreadable["status"] == ("alert" if missing else "unavailable")
    if missing:
        detail = watch.fingerprint("appsumo_events", result)
        assert detail == "appsumo_events:alert:0+settings" and _valid_detail(detail)
        sentence = _sentences(detail)[0]
        assert "product number or signing key is missing" in sentence and "not applied" not in sentence


@pytest.mark.parametrize("answer,status", [(False, "ok"), (True, "alert"), (None, "alert")])
async def test_missing_settings_are_no_fault_before_the_first_offer(store, monkeypatch, answer, status):
    """Nobody can buy yet then. A database that cannot be read still alerts."""
    _connect(monkeypatch, APPSUMO_PRIVATE_KEY="")
    asked = []

    @asynccontextmanager
    async def lease(pool, tenant, **options):
        if answer is None:
            raise RuntimeError("unreachable")

        async def fetchval(query):
            asked.append(query)
            return answer
        yield SimpleNamespace(fetchval=fetchval)

    monkeypatch.setattr("scripts.healthwatch_appsumo.acquire_with_tenant", lease)
    result = (await check_appsumo_deliveries(store, object()))["appsumo_events"]
    assert result["status"] == status and result["settings_missing"] is True
    assert result.get("not_set_up_yet", False) is (answer is False)
    if answer is not None:
        assert "appsumo_tiers" in asked[0] and "appsumo_licenses" in asked[0]


async def test_an_unreadable_database_raises_no_appsumo_alert_while_it_is_off(monkeypatch):
    """The payments check already reports the database itself."""
    _connect(monkeypatch, APPSUMO_ENABLED="")
    assert await check_appsumo_deliveries(None, object()) == {}


def test_the_switched_off_alert_says_what_to_do():
    detail = watch.fingerprint("appsumo_events", {
        "status": "alert", "failed": 0, "signature_refused": False, "settings_missing": False, "switched_off": True})
    assert detail == "appsumo_events:alert:0+off" and _valid_detail(detail)
    sentence = _sentences(detail)[0]
    assert "refunds are not received" in sentence and "APPSUMO_ENABLED" in sentence and "not applied" not in sentence


@pytest.mark.parametrize("failed,signature,evidence,expected", [
    (1, False, "1", "1 AppSumo license message was not applied."),
    (2, False, "2", "2 AppSumo license messages were not applied."),
    (0, True, "0+signature", "signature does not match"),
])
def test_alert_text_reaches_the_team_in_plain_words(failed, signature, evidence, expected):
    detail = watch.fingerprint("appsumo_events", {
        "status": "alert", "failed": failed, "signature_refused": signature})
    assert detail == "appsumo_events:alert:" + evidence and _valid_detail(detail)
    sentence = _sentences(detail)[0]
    assert expected in sentence
    assert ("not applied" in sentence) is bool(failed)
    assert ("somebody else is sending messages" in sentence) is signature
    assert "could not be checked" in _sentences("appsumo_events:unavailable")[0]
