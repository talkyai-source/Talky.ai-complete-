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
        self.count_for = None


@pytest.fixture
def budget(monkeypatch):
    state = _Budget()

    class Conn:
        async def fetchval(self, sql, *args):
            if state.raises:
                raise RuntimeError("db down")
            state.sql.append(sql)
            state.args.append(args)
            if state.count_for is not None:
                return state.count_for(args)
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
        assert "/admin/support/tickets/" not in part and "http" not in part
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
    # the Slack check reads first, then the email check; both on a connection for this tenant
    assert budget.tenants == [TENANT, TENANT]
    assert "tenant_id = $1" in budget.sql[1]
    tenant_arg, kinds = budget.args[1]
    assert tenant_arg == UUID(TENANT) and isinstance(tenant_arg, UUID)
    # a new-ticket alert counts the kinds that are not replies (replies give way first)
    assert kinds == ["email:staff_new_ticket", "email:sla_first_response", "email:sla_resolution"]
    # an attempt that failed counts as well as one that was sent; a suppressed one does not
    assert "to_value IN ('sent', 'failed')" in budget.sql[1]
    assert "interval '1 hour'" in budget.sql[1]


async def test_budget_read_failure_sends_nothing(harness, budget):
    service, records = harness
    budget.raises = True
    await _run(_settings(staff=STAFF))
    assert service.emails == []


# ---- staff console link, alert coverage, customer greeting ----

CONSOLE = "https://console.example.test"
CONSOLE_SENTENCE = "Open it in the staff console: Admin app, Support."


def _with_console(settings, url):
    from dataclasses import replace

    return replace(settings, staff_console_url=url)


async def _alert_parts(service, settings, ticket_id):
    await notifications.alert_staff(None, ticket_id, TENANT, "New urgent support ticket", settings,
                                    kind="staff_new_ticket")
    mail = service.emails[0]
    return mail, service.slacks[0]


@pytest.mark.parametrize("variant", [{"staff": STAFF}, {"fallback": OPS}])
async def test_alert_without_console_url_has_no_ticket_link(harness, variant):
    service, records = harness
    service.slack_result = {"status": "error"}
    mail, slack = await _alert_parts(service, _settings(**variant), uuid4())
    for part in (mail["text"], mail["html"]):
        assert "http" not in part
        assert CONSOLE_SENTENCE in part
        assert "<a " not in part
    assert slack["fields"]["Ticket"] == "SUP-000007"


@pytest.mark.parametrize("variant", [{"staff": STAFF}, {"fallback": OPS}])
async def test_alert_with_console_url_links_the_admin_route(harness, variant):
    service, records = harness
    service.slack_result = {"status": "error"}
    ticket_id = uuid4()
    settings = _with_console(_settings(**variant), CONSOLE)
    mail, slack = await _alert_parts(service, settings, ticket_id)
    expected = f"{CONSOLE}/support/{ticket_id}"
    for part in (mail["text"], mail["html"]):
        assert expected in part
        assert "/admin/support/tickets/" not in part
        assert CONSOLE_SENTENCE not in part
    assert slack["fields"]["Ticket"] == expected


def test_load_settings_console_url(monkeypatch):
    _platform(monkeypatch, None)
    monkeypatch.setenv("SUPPORT_STAFF_CONSOLE_URL", " https://console.example.test/ ")
    assert load_settings().staff_console_url == CONSOLE
    monkeypatch.setenv("SUPPORT_STAFF_CONSOLE_URL", "http://console.example.test")
    assert load_settings().staff_console_url is None
    monkeypatch.setenv("SUPPORT_STAFF_CONSOLE_URL", "")
    assert load_settings().staff_console_url is None
    monkeypatch.delenv("SUPPORT_STAFF_CONSOLE_URL")
    assert load_settings().staff_console_url is None


@pytest.mark.parametrize("priority,headline", [("normal", "New support ticket"), ("low", "New support ticket"),
                                               ("high", "New high support ticket"),
                                               ("urgent", "New urgent support ticket")])
async def test_ticket_created_alerts_staff_for_every_priority(harness, monkeypatch, priority, headline):
    service, records = harness
    calls = []

    async def fake_alert(pool, ticket_id, tenant_id, head, settings, *, kind):
        calls.append((head, kind))

    async def fake_customer(*a, **k):
        return "sent"

    monkeypatch.setattr(notifications, "alert_staff", fake_alert)
    monkeypatch.setattr(notifications, "_email_customer", fake_customer)
    await notifications.ticket_created(None, uuid4(), TENANT, priority, _settings(staff=STAFF))
    assert calls == [(headline, "staff_new_ticket")]


async def test_customer_replied_alerts_staff(harness, monkeypatch):
    calls = []

    async def fake_alert(pool, ticket_id, tenant_id, head, settings, *, kind):
        calls.append((head, kind))

    async def not_recent(*a):
        return False

    monkeypatch.setattr(notifications, "alert_staff", fake_alert)
    monkeypatch.setattr(notifications, "_ticket_alerted_recently", not_recent)
    await notifications.customer_replied(None, uuid4(), TENANT, _settings(staff=STAFF))
    assert calls == [("Customer replied", "staff_customer_reply")]
    assert "staff_customer_reply" in notifications._STAFF_ALERT_KINDS


@pytest.mark.parametrize("template", ["support_ticket_created", "support_staff_reply", "support_ticket_resolved"])
def test_customer_email_without_name_says_hi_there(template):
    rendered = notifications._register_templates().render_email(
        template, name=None, number="SUP-000007", subject="s", link="https://app.example.test/x")
    assert rendered.body.startswith("Hi there,")
    assert rendered.body_html.startswith("<p>Hi there,</p>")
    assert "None" not in rendered.body and "None" not in rendered.body_html


# ---- reply alerts give way first; one ticket does not alert again and again ----

NON_REPLY = ["email:staff_new_ticket", "email:sla_first_response", "email:sla_resolution"]


async def _alert(kind, headline="New urgent support ticket"):
    await notifications.alert_staff(None, uuid4(), TENANT, headline, _settings(staff=STAFF), kind=kind)


async def test_busy_account_suppresses_replies_but_not_urgent(harness, budget):
    service, records = harness
    budget.count_for = lambda args: 10 if len(args[1]) == 4 else 0
    await _alert("staff_new_ticket")
    assert len(service.emails) == 1 and budget.args[-1][1] == NON_REPLY
    await _alert("staff_customer_reply", "Customer replied")
    assert len(service.emails) == 1
    assert len(budget.args[-1][1]) == 4 and "email:staff_customer_reply" in budget.args[-1][1]
    assert ("email:staff_customer_reply", "suppressed") in records


@pytest.mark.parametrize("kind", ["staff_new_ticket", "sla_first_response", "sla_resolution"])
async def test_non_reply_limit_still_protects_the_mailbox(harness, budget, kind):
    service, records = harness
    budget.count_for = lambda args: 10 if len(args[1]) == 3 else 0
    await _alert(kind)
    assert service.emails == [] and (f"email:{kind}", "suppressed") in records


class _Recent:
    def __init__(self):
        self.value, self.raises, self.tenants, self.sql, self.args = None, False, [], [], []


@pytest.fixture
def recent(monkeypatch):
    state = _Recent()

    class Conn:
        async def fetchval(self, sql, *args):
            if "LIMIT 1" not in sql:
                return 0  # the hourly limit's count
            if state.raises:
                raise RuntimeError("db down")
            state.sql.append(sql)
            state.args.append(args)
            return state.value

    @asynccontextmanager
    async def fake_acquire(pool, tenant_id, **kw):
        state.tenants.append(tenant_id)
        yield Conn()

    monkeypatch.setattr(notifications, "acquire_with_tenant", fake_acquire)
    return state


async def _reply():
    await notifications.customer_replied(None, uuid4(), TENANT, _settings(staff=STAFF))


async def test_reply_skipped_when_ticket_alerted_recently(harness, recent, caplog):
    service, records = harness
    recent.value = 1
    with caplog.at_level(logging.INFO):
        await _reply()
    assert service.slacks == [] and service.emails == [] and records == []
    assert "support_reply_alert_skipped" in caplog.text


async def test_reply_alerts_when_not_recent(harness, recent):
    service, records = harness
    await _reply()
    assert len(service.slacks) == 1 and len(service.emails) == 1


async def test_reply_alerts_when_recent_read_fails(harness, recent, caplog):
    service, records = harness
    recent.raises = True
    with caplog.at_level(logging.WARNING):
        await notifications.customer_replied(None, uuid4(), TENANT, _settings(staff=STAFF))
    assert "support_ticket_alert_recent_read_failed" in caplog.text


async def test_recent_statement_names_tenant_and_ticket(harness, recent):
    ticket_id = uuid4()
    await notifications.customer_replied(None, ticket_id, TENANT, _settings(staff=STAFF))
    sql = recent.sql[0]
    assert "tenant_id = $1" in sql and "ticket_id = $2" in sql and "interval '15 minutes'" in sql
    assert recent.tenants[0] == TENANT
    tenant_arg, ticket_arg, kinds = recent.args[0]
    assert tenant_arg == UUID(TENANT) and ticket_arg == ticket_id
    assert sorted(kinds) == sorted(f"{c}:{k}" for c in ("email", "slack") for k in notifications._STAFF_ALERT_KINDS)
    assert len(kinds) == 8


@pytest.fixture
def console(monkeypatch):
    import app.domain.services.support.config as cfg

    monkeypatch.setattr(cfg, "_console_url_warned", False, raising=False)
    return cfg


@pytest.mark.parametrize("raw,expected", [
    ("https://console.example.test/", "https://console.example.test"),
    ("https://console.example.test/base", "https://console.example.test/base"),
    ("https://console.example.test/?x=1", None), ("https://console.example.test/#a", None),
    ("https://", None), ("http://console.example.test", None)])
def test_staff_console_url_validation(console, monkeypatch, raw, expected):
    monkeypatch.setenv("SUPPORT_STAFF_CONSOLE_URL", raw)
    assert console._staff_console_url() == expected


def test_staff_console_url_warning_logged_once(console, monkeypatch, caplog):
    monkeypatch.setenv("SUPPORT_STAFF_CONSOLE_URL", "http://console.example.test")
    with caplog.at_level(logging.WARNING):
        console._staff_console_url()
        console._staff_console_url()
    assert caplog.text.count("support_staff_console_url_ignored") == 1


# ---- Slack posts have an hourly limit per account, like the emails ----

async def test_slack_at_the_limit_is_suppressed_and_fallback_email_still_goes(harness, budget, caplog):
    service, records = harness
    limit = notifications.STAFF_ALERT_SLACK_POSTS_PER_TENANT_PER_HOUR
    budget.count_for = lambda args: limit if args[1][0].startswith("slack:") else 0
    with caplog.at_level(logging.WARNING):
        await _run(_settings(fallback=OPS))
    assert service.slacks == []
    assert ("slack:staff_new_ticket", "suppressed") in records
    assert "support_staff_slack_suppressed" in caplog.text
    assert [m["to"] for m in service.emails] == [OPS]


async def test_slack_below_the_limit_posts(harness, budget):
    service, records = harness
    budget.count_for = lambda args: notifications.STAFF_ALERT_SLACK_POSTS_PER_TENANT_PER_HOUR - 1
    await _run(_settings(staff=STAFF))
    assert len(service.slacks) == 1 and ("slack:staff_new_ticket", "sent") in records


async def test_each_channel_binds_only_its_own_kinds(harness, budget):
    service, records = harness
    await _run(_settings(staff=STAFF))
    slack_kinds, email_kinds = budget.args[0][1], budget.args[1][1]
    assert slack_kinds == ["slack:staff_new_ticket", "slack:sla_first_response", "slack:sla_resolution"]
    assert email_kinds == ["email:staff_new_ticket", "email:sla_first_response", "email:sla_resolution"]
    budget.args.clear()
    await notifications.alert_staff(None, uuid4(), TENANT, "Customer replied", _settings(staff=STAFF),
                                    kind="staff_customer_reply")
    assert len(budget.args[0][1]) == 4 and all(k.startswith("slack:") for k in budget.args[0][1])
    assert len(budget.args[1][1]) == 4 and all(k.startswith("email:") for k in budget.args[1][1])


async def test_unknown_channel_raises(budget):
    with pytest.raises(ValueError):
        await notifications._staff_alert_budget_left(None, TENANT, "staff_new_ticket", channel="sms")


async def test_failing_count_read_posts_and_sends_nothing(harness, budget):
    service, records = harness
    budget.raises = True
    await _run(_settings(staff=STAFF))
    assert service.slacks == [] and service.emails == []
