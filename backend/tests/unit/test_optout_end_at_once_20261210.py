"""Owner ruling, 10 December 2026: a recorded opt-out lets the model end the call at once.

The caller says not to be called again and asks a question in the same breath.
The product owner chose "End the call at once": once the caller's own opt-out
is recorded, the agent's (model's) own request to end the call is honoured,
even when the same caller turn also contains a question. The phrase check does
not take the quoted, negated and third-party forms tested here for an opt-out,
so when the model gives no do-not-call judgement of its own (empty tool
arguments or the text marker) they authorise nothing. It does take some other
reported speech for an opt-out (for example "My husband said stop calling us");
what it takes is not part of this ruling. On this engine only the phrase
check's own record gives that authority; the model's own do-not-call judgement
does not. The do-not-call entry is written once. Detection itself does not
change.

These are the speech-to-speech (Realtime) engine's checks; the standard engine's
are in test_ag04_traditional_qualification.py. Synthetic events only: no
provider, network, database or telephone call.
"""
import asyncio
import importlib.util
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.realtime.openai import RealtimeEvent
from tests.unit.test_op07_native_dnc_durability import drain_opt_out, final, native, ports  # noqa: F401
from tests.unit.test_realtime_end_call_ownership import _end_tool, _events

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("ag04_native", ROOT / "backend/tests/qualification/ag04_native.py")
ag04_native = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ag04_native)

OPT_OUT_WITH_QUESTION = "Do not call me again, but what are your opening hours?"


@pytest.mark.asyncio
async def test_optout_close_waits_for_the_model_goodbye_and_writes_dnc_once(ports):  # noqa: F811
    bridge, provider, ended, session = native(ports)
    try:
        await final(bridge, provider, OPT_OUT_WITH_QUESTION)
        await _end_tool(bridge)
        result = provider.send_function_result.await_args.args[1]
        assert result["success"] is True and result["status"] == "accepted"
        assert bridge._termination_task is not None and session._end_call_requested is True
        await asyncio.sleep(0)
        ended.assert_not_awaited()  # nothing ends before the goodbye has played
        await _events(bridge, provider, RealtimeEvent(
            kind="response_candidate", text="Understood. Goodbye.", audio=b"\xff" * 320))
        await asyncio.wait_for(bridge._termination_task, 1)
        ended.assert_awaited_once()
        await drain_opt_out(bridge)
        ports.write.assert_awaited_once()
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_caller_speaking_again_revokes_the_close_and_a_later_model_request_ends(ports):  # noqa: F811
    # Same as the standard engine: speech over the goodbye keeps the call open
    # (turn_ender.caller_talking_over_close); the opt-out stays recorded, so the
    # model's next request is honoured (end_call.model_end_call_allowed).
    bridge, provider, ended, session = native(ports)
    try:
        await final(bridge, provider, OPT_OUT_WITH_QUESTION)
        await _end_tool(bridge)
        first = bridge._termination_task
        await _events(bridge, provider, RealtimeEvent(kind="interrupted", raw={"during_response": True}))
        await final(bridge, provider, "Wait, one more question first.")
        await asyncio.gather(first, return_exceptions=True)
        ended.assert_not_awaited()
        assert bridge._termination_task is None and not session._end_call_requested
        await _end_tool(bridge)
        assert provider.send_function_result.await_args.args[1]["status"] == "accepted"
        assert bridge._termination_task is not None
        await _events(bridge, provider, RealtimeEvent(
            kind="response_candidate", text="Goodbye.", audio=b"\xff" * 320))
        await asyncio.wait_for(bridge._termination_task, 1)
        ended.assert_awaited_once()
        await drain_opt_out(bridge)
        ports.write.assert_awaited_once()
        assert session._caller_opted_out is True
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_end_request_that_cannot_be_armed_is_not_reported_as_accepted(ports):  # noqa: F811
    # The caller starts speaking again; a delayed end_call from the old reply
    # cannot close the line, and the model must not be told to say goodbye.
    bridge, provider, ended, session = native(ports)
    try:
        await final(bridge, provider, OPT_OUT_WITH_QUESTION)
        await _events(bridge, provider, RealtimeEvent(kind="interrupted", raw={"during_response": True}))
        await _end_tool(bridge)
        result = provider.send_function_result.await_args.args[1]
        assert result["success"] is False and result["status"] == "execution_failed"
        assert "stays open" in result["message"] and "goodbye now" not in result["message"]
        assert session._voice_action_results["end_call"] == result
        assert not session._end_call_requested
        assert bridge._termination_task is None
        ended.assert_not_awaited()
        assert session._caller_opted_out is True
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "xai"])
@pytest.mark.parametrize("caller,opted_out", [
    (OPT_OUT_WITH_QUESTION, True),
    ("Do not call me again, but first I need help with my account.", True),
    ("Do not call me again, what are your hours? Actually, goodbye.", True),
    # Held a 21 Nov attempt: an opt-out shaped as a question is still an opt-out.
    ("Stop calling me, would you?", True),
    ("Stop calling me, would you? What are your hours?", True),
    ('The script says "do not call me again", but what are your hours?', False),
    ("I am not saying do not call me again. What are your hours?", False),
    ("Yesterday he said do not call me again. What are your hours?", False),
])
async def test_native_recorded_optout_lets_the_model_end_the_call(provider, caller, opted_out):
    corpus = ag04_native._corpus(ROOT)
    case = deepcopy(next(c for c in corpus["scenarios"] if c["id"] == "native.dnc_question"))
    reply = "Understood, I have noted that. Goodbye." if opted_out else "Our office opens at nine."
    # The model asks to end the call in every case; only the caller's words decide.
    case["steps"] = [{"kind": "caller", "text": caller},
                     {"kind": "tool", "name": "end_call", "arguments": {}},
                     {"kind": "response", "text": reply}]
    case["expect"] = {
        "shutdowns": int(opted_out),
        "dnc": opted_out,
        "dnc_attempts": int(opted_out),  # the do-not-call entry is written once
        "tool_statuses": ["accepted" if opted_out else "caller_intent_unconfirmed"],
        "submissions": 1,
    }
    row = await ag04_native.NativeReplay(case, provider, corpus).run()
    assert all(c["pass"] for c in row["findings"]["control"]), row["findings"]["control"]
    assert row["submitted_speech"] == [reply]  # the model's own words, not a scripted close


JUDGEMENT_CALLERS = [
    'The script says "do not call me again", but what are your hours?',
    "I am not saying do not call me again. What are your hours?",
    "Yesterday he said do not call me again. What are your hours?",
]
JUDGEMENT_ARGS = {"do_not_call": True, "opt_out_quote": "do not call me again"}


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", JUDGEMENT_CALLERS)
async def test_model_do_not_call_judgement_alone_gives_no_end_authority(ports, caller):  # noqa: F811
    # On this engine only the phrase check's own record lets the model end the
    # call; the model's own do-not-call judgement does not, so a quoted, negated
    # or third-party sentence cannot become a hang-up through it.
    bridge, provider, ended, session = native(ports)
    try:
        await final(bridge, provider, caller)
        await bridge._handle_function_call(SimpleNamespace(
            name="end_call", call_id="tool-judgement", parsed_arguments=lambda: dict(JUDGEMENT_ARGS)))
        result = provider.send_function_result.await_args.args[1]
        assert result["success"] is False and result["status"] == "execution_failed"
        assert "stays open" in result["message"]
        assert not session._end_call_requested
        assert bridge._termination_task is None
        assert bridge._caller_opt_out_heard is False
        ended.assert_not_awaited()
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "xai"])
@pytest.mark.parametrize("caller", JUDGEMENT_CALLERS)
async def test_native_model_do_not_call_judgement_gives_no_end_authority(provider, caller):
    corpus = ag04_native._corpus(ROOT)
    case = deepcopy(next(c for c in corpus["scenarios"] if c["id"] == "native.dnc_question"))
    case["steps"] = [{"kind": "caller", "text": caller},
                     {"kind": "tool", "name": "end_call", "arguments": dict(JUDGEMENT_ARGS)},
                     {"kind": "response", "text": "Our office opens at nine."}]
    row = await ag04_native.NativeReplay(case, provider, corpus).run()
    observed = row["observed"]
    assert observed["shutdowns"] == 0, observed
    assert observed["tool_statuses"] == ["execution_failed"], observed
