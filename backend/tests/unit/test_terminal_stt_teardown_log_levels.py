"""A terminal STT failure (both recognisers silent) is a designed fast hang-up:
it must not write ERROR lines or a traceback at the two teardown places, while
the teardown itself is unchanged. Any other exception still logs ERROR."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.domain.services.telephony import lifecycle
from app.domain.services.voice_pipeline.audio_ingest import TerminalSTTError
from app.domain.services.voice_pipeline_service import VoicePipelineService


async def _failed_task(exc):
    async def _boom():
        raise exc

    t = asyncio.ensure_future(_boom())
    await asyncio.wait([t])
    return t


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc, expect_error",
    [(TerminalSTTError("both silent"), False), (RuntimeError("x"), True)],
)
async def test_pipeline_done_cb_level_and_teardown(caplog, monkeypatch, exc, expect_error):
    vs = SimpleNamespace(pipeline_task=None)
    monkeypatch.setattr(
        lifecycle, "_state", lambda: SimpleNamespace(get_voice_session=lambda cid: vs)
    )
    scheduled = []
    monkeypatch.setattr(lifecycle, "_force_end_and_hangup", lambda cid: ("hangup", cid))
    monkeypatch.setattr(lifecycle, "_track_task", lambda c: scheduled.append(c))
    task = await _failed_task(exc)
    vs.pipeline_task = task
    caplog.set_level("DEBUG")
    lifecycle._pipeline_done_cb(task, "call-12345678901")
    assert bool(_errors(caplog)) is expect_error
    assert vs._pipeline_failed is True
    assert scheduled == [("hangup", "call-12345678901")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc, expect_error",
    [(TerminalSTTError("both silent"), False), (RuntimeError("x"), True)],
)
async def test_start_pipeline_level_and_reraise(caplog, exc, expect_error):
    svc = VoicePipelineService.__new__(VoicePipelineService)
    svc._barge_in_events = {}
    svc.media_gateway = MagicMock()
    svc._pending_llm_tasks = {}
    svc._turn_epochs = {}
    svc._barge_in_epoch = {}
    svc._utterance_seq = {}
    svc.latency_tracker = MagicMock()

    async def _raise(*a, **k):
        raise exc

    svc.process_audio_stream = _raise
    session = SimpleNamespace(call_id="c1", tenant_id=None)
    caplog.set_level("DEBUG")
    try:
        await svc.start_pipeline(session, SimpleNamespace(), None)
    except TerminalSTTError:
        assert not expect_error
    except Exception:
        pytest.fail("only TerminalSTTError may propagate")
    else:
        assert expect_error  # generic errors are absorbed as today
    errs = _errors(caplog)
    assert bool(errs) is expect_error
    if not expect_error:
        assert not any(r.exc_info for r in caplog.records)
    else:
        assert any(r.exc_info for r in errs)
