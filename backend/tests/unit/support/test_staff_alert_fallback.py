"""Staff alerts fall back to the platform operations address, with no customer text."""
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.domain.services.support import config as support_config
from app.domain.services.support import notifications
from app.domain.services.support.config import SupportSettings, load_settings

SUBJECT_MARK = "ZZTOPSECRETSUBJECT"
TENANT_MARK = "QQTENANTNAME"
STAFF = "staff@example.test"
OPS = "ops@example.test"


def _platform(monkeypatch, value=None, raises=False):
    import app.core.config as core_config

    def fake():
        if raises:
            raise RuntimeError("boom")
        return SimpleNamespace(talky_alert_email_to=value)

    monkeypatch.setattr(core_config, "get_settings", fake)


def test_load_settings_only_platform_address(monkeypatch):
    monkeypatch.delenv("SUPPORT_STAFF_ALERT_EMAIL", raising=False)
    _platform(monkeypatch, " ops@example.test ")
    s = load_settings()
    assert s.staff_alert_email is None and s.fallback_alert_email == OPS


def test_load_settings_both(monkeypatch):
    monkeypatch.setenv("SUPPORT_STAFF_ALERT_EMAIL", STAFF)
    _platform(monkeypatch, OPS)
    s = load_settings()
    assert s.staff_alert_email == STAFF and s.fallback_alert_email == OPS


def test_load_settings_neither(monkeypatch):
    monkeypatch.delenv("SUPPORT_STAFF_ALERT_EMAIL", raising=False)
    _platform(monkeypatch, None)
    s = load_settings()
    assert s.staff_alert_email is None and s.fallback_alert_email is None


def test_load_settings_platform_read_raises(monkeypatch):
    monkeypatch.delenv("SUPPORT_STAFF_ALERT_EMAIL", raising=False)
    _platform(monkeypatch, raises=True)
    assert load_settings().fallback_alert_email is None


def _settings(staff=None, fallback=None):
    kwargs = dict(enabled=True, bot_enabled=True, allowlist=frozenset(), allowlist_valid=True, bot_model="m",
                  rate_limit_per_minute=10, daily_message_cap_per_tenant=300, max_turns=20,
                  attachment_max_bytes=1024, transcript_retention_days=180, staff_alert_email=staff,
                  app_base_url="https://app.example.test")
    if "fallback_alert_email" in SupportSettings.__dataclass_fields__:
        kwargs["fallback_alert_email"] = fallback
    return SupportSettings(**kwargs)


class _Service:
    def __init__(self, fail_email=False):
        self.emails, self.slacks, self.fail_email = [], [], fail_email
        self.slack_result = {"status": "success"}

    async def send_slack_notification(self, **kw):
        self.slacks.append(kw)
        if isinstance(self.slack_result, Exception):
            raise self.slack_result
        return self.slack_result

    async def send_email(self, to, subject, html, text_body=None):
        if self.fail_email:
            raise RuntimeError("smtp down")
        self.emails.append({"to": to, "subject": subject, "html": html, "text": text_body})
        return {"status": "success"}


class _Budget:
    def __init__(self):
        self.count, self.raises, self.tenants, self.sql, self.args = 0, False, [], [], []


@pytest.fixture
def budget(monkeypatch):
    state = _Budget()

    class Conn:
        async def fetchval(self, sql, *args):
            if state.raises:
                raise RuntimeError("db down")
            state.sql.append(sql)
            state.args.append(args)
            return state.count

    @asynccontextmanager
    async def fake_acquire(pool, tenant_id, **kw):
        state.tenants.append(tenant_id)
        yield Conn()

    monkeypatch.setattr(notifications, "acquire_with_tenant", fake_acquire)
    return state


@pytest.fixture
def harness(monkeypatch, budget):
    service = _Service()
    records = []

    async def contact(pool, ticket_id, tenant_id):
        return {"id": ticket_id, "number": 7, "subject": f"My card was charged twice {SUBJECT_MARK}",
                "priority": "urgent", "category": "billing-QQCATEGORY", "email": "requester@example.test",
                "name": "Pat QQREQUESTERNAME", "tenant": f"Acme Dental {TENANT_MARK}"}

    async def record(pool, ticket_id, tenant_id, kind, outcome):
        records.append((kind, outcome))

    monkeypatch.setattr(notifications, "_contact", contact)
    monkeypatch.setattr(notifications, "_record", record)
    monkeypatch.setattr(notifications, "get_notification_service", lambda: service)
    return service, records


TENANT = str(uuid4())


async def _run(settings):
    await notifications.alert_staff(None, uuid4(), TENANT, "New urgent support ticket", settings,
                                    kind="staff_new_ticket")


async def test_staff_address_uses_full_template(harness):
    service, records = harness
    await _run(_settings(staff=STAFF))
    assert len(service.emails) == 1 and service.emails[0]["to"] == STAFF
    assert SUBJECT_MARK in service.emails[0]["text"]
    assert len(service.slacks) == 1


async def test_fallback_only_sends_minimal_email(harness):
    service, records = harness
    service.slack_result = {"status": "error"}
    await _run(_settings(fallback=OPS))
    assert len(service.emails) == 1 and service.emails[0]["to"] == OPS
    mail = service.emails[0]
    for part in (mail["subject"], mail["text"], mail["html"]):
        assert "SUP-000007" in part
        for hidden in (SUBJECT_MARK, TENANT_MARK, "requester@example.test", "QQREQUESTERNAME", "QQCATEGORY"):
            assert hidden not in part
    for part in (mail["subject"], mail["text"]):
        assert "urgent" in part.lower()
    for part in (mail["text"], mail["html"]):
        assert "/admin/support/tickets/" in part
    assert records.count(("email:staff_new_ticket", "sent")) == 1
    assert [r for r in records if r[0].startswith("email:")] == [("email:staff_new_ticket", "sent")]
    assert len(service.slacks) == 1


async def test_both_set_goes_only_to_staff(harness):
    service, records = harness
    await _run(_settings(staff=STAFF, fallback=OPS))
    assert [m["to"] for m in service.emails] == [STAFF]
    assert SUBJECT_MARK in service.emails[0]["text"]
    assert len(service.slacks) == 1


async def test_neither_sends_no_email(harness):
    service, records = harness
    await _run(_settings())
    assert service.emails == [] and len(service.slacks) == 1
    assert not [r for r in records if r[0].startswith("email:")]


async def test_fallback_send_failure_is_recorded_not_raised(harness):
    service, records = harness
    service.slack_result = {"status": "error"}
    service.fail_email = True
    await _run(_settings(fallback=OPS))
    assert ("email:staff_new_ticket", "failed") in records
    assert len(service.slacks) == 1


def _emails(records):
    return [r for r in records if r[0].startswith("email:")]


async def test_slack_sent_means_no_fallback_email(harness):
    service, records = harness
    await _run(_settings(fallback=OPS))
    assert service.emails == [] and _emails(records) == []


@pytest.mark.parametrize("result", [{"status": "error"}, RuntimeError("slack down")])
async def test_slack_failed_still_sends_fallback(harness, result):
    service, records = harness
    service.slack_result = result
    await _run(_settings(fallback=OPS))
    assert [m["to"] for m in service.emails] == [OPS]


async def test_slack_sent_does_not_stop_staff_email(harness):
    service, records = harness
    await _run(_settings(staff=STAFF))
    assert [m["to"] for m in service.emails] == [STAFF]


@pytest.mark.parametrize("settings_kwargs", [{"staff": STAFF}, {"fallback": OPS}])
async def test_budget_exhausted_suppresses_email(harness, budget, caplog, settings_kwargs):
    service, records = harness
    service.slack_result = {"status": "error"}
    budget.count = 10
    with caplog.at_level(logging.WARNING):
        await _run(_settings(**settings_kwargs))
    assert service.emails == []
    assert _emails(records) == [("email:staff_new_ticket", "suppressed")]
    assert "support_staff_alert_suppressed" in caplog.text


@pytest.mark.parametrize("settings_kwargs", [{"staff": STAFF}, {"fallback": OPS}])
async def test_budget_nine_still_sends(harness, budget, settings_kwargs):
    service, records = harness
    service.slack_result = {"status": "error"}
    budget.count = 9
    await _run(_settings(**settings_kwargs))
    assert len(service.emails) == 1
    assert _emails(records) == [("email:staff_new_ticket", "sent")]


async def test_budget_statement_is_scoped_to_the_tenant(harness, budget):
    service, records = harness
    await _run(_settings(staff=STAFF))
    assert budget.tenants == [TENANT]
    assert "tenant_id = $1" in budget.sql[0]
    tenant_arg, kinds = budget.args[0]
    assert tenant_arg == UUID(TENANT) and isinstance(tenant_arg, UUID)
    assert kinds == ["email:staff_new_ticket", "email:sla_first_response", "email:sla_resolution"]
    # an attempt that failed counts as well as one that was sent; a suppressed one does not
    assert "to_value IN ('sent', 'failed')" in budget.sql[0]
    assert "interval '1 hour'" in budget.sql[0]


async def test_budget_read_failure_sends_nothing(harness, budget):
    service, records = harness
    budget.raises = True
    await _run(_settings(staff=STAFF))
    assert service.emails == []
