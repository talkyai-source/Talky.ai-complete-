"""The assistant's model call: reasoning effort, token limit, final-call retry, safe error log."""
import json
import logging
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from app.domain.services.support.bot import runner
from app.domain.services.support.bot.diagnostics import ToolOutcome
from app.domain.services.support.bot.types import BotRequest, ToolTrace

GOOD = json.dumps({"answer": "ok", "sources": [], "resolution_prompt": True, "needs_clarification": False,
                   "propose_escalation": False, "escalation_reason": "", "category": "billing"})
MARK = "ZZPROVIDERMESSAGE"


def resp(content=None, calls=None):
    return NS(choices=[NS(message=NS(content=content, tool_calls=calls))])


def tool_call():
    return NS(id="c1", function=NS(name="get_account_overview", arguments="{}"))


class FakeClient:
    def __init__(self, script):
        self.script, self.requests = list(script), []
        self.chat = NS(completions=NS(create=self.create))

    async def create(self, **kw):
        self.requests.append(kw)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeExec:
    async def execute(self, name, raw):
        return ToolOutcome({"ok": 1}, ToolTrace(name, "x"))


class ProviderError(Exception):
    def __init__(self, status_code, code, body_style=False):
        super().__init__(MARK)
        self.status_code = status_code
        if body_style:
            self.body = {"error": {"code": code}}
        else:
            self.code = code


def req(model):
    return BotRequest(tenant_id="t", user_id="u", user_text="help", model=model)


async def _run(client, model="openai/gpt-oss-20b"):
    return await runner.run_turn(req(model), executor=FakeExec(),
                                 client_factory=lambda m: (client, lambda a: a))


async def test_gpt_oss_calls_carry_low_effort_and_limit():
    c = FakeClient([resp(calls=[tool_call()]), resp(content="done"), resp(GOOD)])
    turn = await _run(c)
    assert turn.error is None and len(c.requests) == 3
    for kw in c.requests:
        assert kw["reasoning_effort"] == "low" and kw["max_tokens"] == 1600


async def test_other_models_get_no_reasoning_effort():
    c = FakeClient([resp(calls=[tool_call()]), resp(content="done"), resp(GOOD)])
    await _run(c, model="llama-3.3-70b-versatile")
    assert len(c.requests) == 3
    assert all("reasoning_effort" not in kw for kw in c.requests)


async def test_final_call_says_no_tools():
    c = FakeClient([resp(content="x"), resp(GOOD)])
    await _run(c)
    final = c.requests[-1]
    assert final["messages"][-1]["role"] == "user"
    assert final["messages"][-1]["content"].startswith("Do not call any tool now.")


@pytest.mark.parametrize("body_style", [False, True])
async def test_final_retried_once_on_tool_use_failed(body_style):
    c = FakeClient([resp(content="x"), ProviderError(400, "tool_use_failed", body_style), resp(GOOD)])
    turn = await _run(c)
    assert turn.error is None and turn.answer == "ok"
    finals = c.requests[1:]
    assert len(finals) == 2
    assert finals[1]["messages"][-1] == {"role": "user",
                                         "content": "Reply with the JSON object only. No tool calls."}
    assert finals[1]["messages"][:-1] == finals[0]["messages"]


async def test_second_tool_use_failed_is_a_failed_turn():
    c = FakeClient([resp(content="x"), ProviderError(400, "tool_use_failed"), ProviderError(400, "tool_use_failed")])
    turn = await _run(c)
    assert turn.error == "provider_error" and len(c.requests) == 3


async def test_other_400_is_not_retried():
    c = FakeClient([resp(content="x"), ProviderError(400, "invalid_request_error")])
    turn = await _run(c)
    assert turn.error == "provider_error" and len(c.requests) == 2


async def test_provider_error_log_has_status_and_code_not_message(caplog):
    c = FakeClient([resp(content="x"), ProviderError(400, "other_code")])
    with caplog.at_level(logging.WARNING):
        await _run(c)
    assert "status=400 code=other_code" in caplog.text
    assert MARK not in caplog.text


async def test_log_line_for_tool_use_failed(caplog):
    c = FakeClient([resp(content="x"), ProviderError(400, "tool_use_failed"), ProviderError(400, "tool_use_failed")])
    with caplog.at_level(logging.INFO):
        await _run(c)
    assert "status=400 code=tool_use_failed" in caplog.text
    assert "support_bot_final_retry reason=tool_use_failed" in caplog.text
    assert MARK not in caplog.text


# ---- the customer's reply route schedules the staff alert once ----


def _real_request():
    """The reply route is rate limited, and SlowAPI needs a real Starlette Request."""
    from starlette.requests import Request

    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b"",
                    "client": ("127.0.0.1", 1), "app": None})


async def test_new_reply_schedules_customer_replied(monkeypatch):
    from starlette.responses import Response
    from app.api.v1.endpoints.support import tickets as route
    from app.domain.services.support.ticket_service import WriteResult

    async def fake_add(pool, actor, ticket_id, **kw):
        return WriteResult({"id": "m"}, 201)

    monkeypatch.setattr(route.tickets, "add_customer_message", fake_add)
    added = []
    background = NS(add_task=lambda fn, *a: added.append((fn, a)))
    actor = NS(tenant_id="tenant-1", user_id="u")
    actor.require_tenant = lambda: "tenant-1"
    ticket_id, pool, settings = uuid4(), object(), object()
    body = NS(request_id=uuid4(), body="hello", attachment_ids=[])
    await route.reply(_real_request(), Response(), ticket_id, body, background, actor=actor, pool=pool,
                      settings=settings)
    assert added == [(route.notifications.customer_replied, (pool, ticket_id, "tenant-1", settings))]


async def test_replayed_reply_does_not_alert(monkeypatch):
    from starlette.responses import Response
    from app.api.v1.endpoints.support import tickets as route
    from app.domain.services.support.ticket_service import WriteResult

    async def fake_add(pool, actor, ticket_id, **kw):
        return WriteResult({"id": "m"}, 200, replayed=True)

    monkeypatch.setattr(route.tickets, "add_customer_message", fake_add)
    added = []
    background = NS(add_task=lambda fn, *a: added.append((fn, a)))
    actor = NS(tenant_id="tenant-1", user_id="u")
    actor.require_tenant = lambda: "tenant-1"
    body = NS(request_id=uuid4(), body="hello", attachment_ids=[])
    await route.reply(_real_request(), Response(), uuid4(), body, background, actor=actor, pool=object(),
                      settings=object())
    assert added == []
