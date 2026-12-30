"""HTTP behaviour: AI benchmark, LLM test, voice clone and the Ask AI greeting."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.v1.dependencies import get_db_client
from app.api.v1.endpoints import ai_options, ask_ai_ws
from app.api.v1.endpoints.ai_options import benchmark, clone, testing
from app.domain.models.ai_config import GroqModel
from app.domain.services import credential_resolver
from app.infrastructure.llm import groq as groq_module
from app.infrastructure.tts import cartesia as cartesia_module
from app.infrastructure.tts.elevenlabs_clone import ElevenLabsCloneError
from tests.unit.test_route_behaviour_b_fakes import WORKSPACE, FakePool, account, build_app, call

BENCH = "/api/v1/ai-options/benchmark"
LLM_TEST = "/api/v1/ai-options/test/llm"
CLONE = "/api/v1/ai-options/voices/clone"


@pytest.fixture(autouse=True)
def _no_container_pool(monkeypatch):
    """Permissions then come from the role defaults, whatever ran before."""
    def unavailable():
        raise RuntimeError("Container not initialized")

    monkeypatch.setattr("app.core.container.get_db_pool_from_container", unavailable)


class FakeLLM:
    instances: list["FakeLLM"] = []
    error: Exception | None = None

    def __init__(self):
        self.config = None
        self.cleaned = False
        FakeLLM.instances.append(self)

    async def initialize(self, config):
        self.config = config

    async def stream_chat(self, **kwargs):
        self.request = kwargs
        if FakeLLM.error:
            raise FakeLLM.error
        for token in ("Hello", " there"):
            yield token

    async def cleanup(self):
        self.cleaned = True


class FakeTTS:
    instances: list["FakeTTS"] = []
    error: Exception | None = None

    def __init__(self):
        self.spoken: list[str] = []
        self.cleaned = False
        FakeTTS.instances.append(self)

    async def initialize(self, config):
        self.config = config

    async def stream_synthesize(self, *, text, voice_id, sample_rate):
        self.spoken.append(text)
        if FakeTTS.error:
            raise FakeTTS.error
        yield SimpleNamespace(data=b"\x01\x02\x03\x04")

    async def cleanup(self):
        self.cleaned = True


class FakeResolver:
    def __init__(self, key):
        self.key = key
        self.asked: list[tuple] = []

    async def resolve(self, provider, *, tenant_id=None, env_var=None, **_kwargs):
        self.asked.append((provider, tenant_id))
        return self.key


@pytest.fixture(autouse=True)
def _fresh_fakes():
    FakeLLM.instances, FakeLLM.error = [], None
    FakeTTS.instances, FakeTTS.error = [], None


@pytest.fixture
def bench_edges(monkeypatch):
    monkeypatch.setattr(benchmark, "GroqLLMProvider", FakeLLM)
    monkeypatch.setattr(benchmark, "OpenAILLMProvider", FakeLLM)
    monkeypatch.setattr(benchmark, "DeepgramTTSProvider", FakeTTS)
    monkeypatch.setenv("GROQ_API_KEY", uuid4().hex)
    monkeypatch.setenv("DEEPGRAM_API_KEY", uuid4().hex)


def _bench_config(**changes):
    return {"llm_provider": "groq", "llm_model": GroqModel.GPT_OSS_20B.value, "tts_provider": "deepgram",
            "tts_voice_id": "aura-zeus-en", **changes}


# ---- 19. POST /ai-options/benchmark ----------------------------------------

async def test_benchmark_drives_the_chosen_model_and_speaks_its_answer(bench_edges):
    response = await call(build_app(ai_options.router, user=account()), "POST", BENCH, json=_bench_config())
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"llm_first_token_ms", "llm_total_ms", "tts_first_audio_ms",
                         "tts_total_ms", "total_pipeline_ms"}
    assert body["total_pipeline_ms"] == pytest.approx(body["llm_total_ms"] + body["tts_total_ms"])
    llm, tts = FakeLLM.instances[0], FakeTTS.instances[0]
    assert llm.config["model"] == GroqModel.GPT_OSS_20B.value
    assert tts.spoken == ["Hello there"]
    assert llm.cleaned and tts.cleaned


async def test_benchmark_resolves_an_openai_key_for_the_callers_workspace(bench_edges, monkeypatch):
    resolver = FakeResolver(uuid4().hex)
    monkeypatch.setattr(credential_resolver, "get_credential_resolver", lambda: resolver)
    response = await call(build_app(ai_options.router, user=account()), "POST", BENCH,
                          json=_bench_config(llm_provider="openai", llm_model="synthetic-model"))
    assert response.status_code == 200, response.text
    assert resolver.asked == [("openai", WORKSPACE)]
    assert FakeLLM.instances[0].config["api_key"] == resolver.key


@pytest.mark.parametrize("user,expected", [(None, 401), (account(role="user"), 403)])
async def test_benchmark_refuses_callers_without_the_right(bench_edges, user, expected):
    response = await call(build_app(ai_options.router, user=user), "POST", BENCH, json=_bench_config())
    assert response.status_code == expected, response.text
    assert FakeLLM.instances == []


async def test_benchmark_provider_failure_is_reported_without_provider_detail(bench_edges):
    FakeLLM.error = ConnectionError("synthetic-private-provider-detail")
    response = await call(build_app(ai_options.router, user=account()), "POST", BENCH, json=_bench_config())
    assert response.status_code == 500
    assert "synthetic-private-provider-detail" not in response.text


@pytest.mark.parametrize("provider,expected", [("cartesia", 400), ("deepgram", 503)])
async def test_benchmark_keeps_its_own_refusal_status(bench_edges, monkeypatch, provider, expected):
    monkeypatch.delenv("DEEPGRAM_API_KEY")
    response = await call(build_app(ai_options.router, user=account()), "POST", BENCH,
                          json=_bench_config(tts_provider=provider))
    assert response.status_code == expected, response.text


# ---- 20. POST /ai-options/test/llm -----------------------------------------

@pytest.fixture
def llm_edges(monkeypatch):
    resolver = FakeResolver(uuid4().hex)
    monkeypatch.setattr(credential_resolver, "get_credential_resolver", lambda: resolver)
    monkeypatch.setattr(testing, "GroqLLMProvider", FakeLLM)
    monkeypatch.setattr(groq_module, "GroqLLMProvider", FakeLLM)
    return resolver


def _llm_body(**changes):
    return {"model": GroqModel.GPT_OSS_20B.value, "message": "Say hello", "max_tokens": 12, **changes}


async def test_llm_test_returns_the_reply_using_the_workspace_key(llm_edges):
    response = await call(build_app(ai_options.router, user=account()), "POST", LLM_TEST, json=_llm_body())
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["response"], body["total_tokens"], body["model"]) == ("Hello there", 2, GroqModel.GPT_OSS_20B.value)
    assert llm_edges.asked == [("groq", WORKSPACE)]
    llm = FakeLLM.instances[0]
    assert llm.config["api_key"] == llm_edges.key
    assert llm.request["messages"][0].content == "Say hello" and llm.request["max_tokens"] == 12
    assert llm.cleaned


@pytest.mark.parametrize("user,expected", [(None, 401), (account(role="user"), 403)])
async def test_llm_test_refuses_callers_without_the_right(llm_edges, user, expected):
    response = await call(build_app(ai_options.router, user=user), "POST", LLM_TEST, json=_llm_body())
    assert response.status_code == expected, response.text
    assert llm_edges.asked == [] and FakeLLM.instances == []


@pytest.mark.parametrize("model,key,expected", [("no-such-model", "x", 400), (GroqModel.GPT_OSS_20B.value, None, 503)])
async def test_llm_test_refuses_an_unknown_model_or_a_missing_key(llm_edges, model, key, expected):
    llm_edges.key = key
    response = await call(build_app(ai_options.router, user=account()), "POST", LLM_TEST, json=_llm_body(model=model))
    assert response.status_code == expected, response.text
    assert FakeLLM.instances == []


async def test_llm_test_provider_failure_hides_detail_and_still_cleans_up(llm_edges):
    FakeLLM.error = ConnectionError("synthetic-private-provider-detail")
    response = await call(build_app(ai_options.router, user=account()), "POST", LLM_TEST, json=_llm_body())
    assert response.status_code == 500
    assert "synthetic-private-provider-detail" not in response.text
    assert FakeLLM.instances[0].cleaned


# ---- 21. POST /ai-options/voices/clone -------------------------------------

@pytest.fixture
def clone_edges(monkeypatch):
    sent: list[dict] = []

    async def fake_clone(*, name, samples):
        sent.append({"name": name, "samples": samples})
        return "voice-synthetic-1"

    monkeypatch.setenv("ELEVENLABS_API_KEY", uuid4().hex)
    monkeypatch.setattr(clone, "clone_voice_instant", fake_clone)
    return sent


def _clone_pool(used=0):
    def inserted(tenant_id, voice_id, name, created_by, consent_at):
        return {"id": uuid4(), "voice_id": voice_id, "name": name, "provider": "elevenlabs",
                "created_by": created_by, "consent_at": consent_at, "status": "ready",
                "created_at": datetime.now(timezone.utc)}

    return FakePool(("SELECT COUNT(*) FROM cloned_voices", used), ("INSERT INTO cloned_voices", inserted))


async def _post_clone(user, pool, consent="true", file=("sample.wav", b"RIFF-synthetic", "audio/wav")):
    app = build_app(ai_options.router, user=user,
                    overrides={get_db_client: lambda: SimpleNamespace(pool=pool)})
    return await call(app, "POST", CLONE, data={"name": "  Front desk ", "consent": consent}, files={"file": file})


async def test_clone_sends_the_sample_and_records_it_for_the_callers_workspace(clone_edges):
    pool = _clone_pool()
    response = await _post_clone(account(), pool)
    assert response.status_code == 201, response.text
    assert response.json()["voice_id"] == "voice-synthetic-1"
    assert clone_edges == [{"name": "Front desk", "samples": [("sample.wav", b"RIFF-synthetic", "audio/wav")]}]
    [(_sql, args)] = pool.conn.statements("INSERT INTO cloned_voices")
    assert args[:4] == (WORKSPACE, "voice-synthetic-1", "Front desk", "person@example.com")
    [(_sql, counted)] = pool.conn.statements("SELECT COUNT(*) FROM cloned_voices")
    assert counted == (WORKSPACE,)


@pytest.mark.parametrize("user,expected", [
    (None, 401), (account(role="user"), 403), (account(tenant_id=None), 403),
])
async def test_clone_refuses_callers_without_the_right(clone_edges, user, expected):
    pool = _clone_pool()
    response = await _post_clone(user, pool)
    assert response.status_code == expected, response.text
    assert clone_edges == [] and pool.conn.log == []


@pytest.mark.parametrize("used,consent,file,expected", [
    (99, "true", ("sample.wav", b"RIFF", "audio/wav"), 409),
    (0, "false", ("sample.wav", b"RIFF", "audio/wav"), 400),
    (0, "true", ("notes.txt", b"text", "text/plain"), 400),
    (0, "true", ("sample.wav", b"", "audio/wav"), 400),
])
async def test_clone_refuses_before_spending_a_provider_slot(clone_edges, used, consent, file, expected):
    pool = _clone_pool(used)
    response = await _post_clone(account(), pool, consent=consent, file=file)
    assert response.status_code == expected, response.text
    assert clone_edges == [] and not pool.conn.statements("INSERT INTO cloned_voices")


async def test_clone_provider_rejection_is_a_502_and_records_nothing(clone_edges, monkeypatch):
    async def rejected(**_kwargs):
        raise ElevenLabsCloneError("synthetic-private-provider-detail")

    monkeypatch.setattr(clone, "clone_voice_instant", rejected)
    pool = _clone_pool()
    response = await _post_clone(account(), pool)
    assert response.status_code == 502, response.text
    assert not pool.conn.statements("INSERT INTO cloned_voices")


# ---- 22. GET /ask-ai/greeting (public by design) ---------------------------

@pytest.fixture
def greeting_edges(monkeypatch):
    resolver = FakeResolver(uuid4().hex)
    monkeypatch.setattr(credential_resolver, "get_credential_resolver", lambda: resolver)
    monkeypatch.setattr(cartesia_module, "CartesiaTTSProvider", FakeTTS)
    monkeypatch.setattr(ask_ai_ws, "_greeting_audio_cache", None)
    return resolver


async def test_greeting_needs_no_sign_in_and_is_synthesised_only_once(greeting_edges):
    app = build_app(ask_ai_ws.router)
    first = await call(app, "GET", "/api/v1/ask-ai/greeting")
    second = await call(app, "GET", "/api/v1/ask-ai/greeting")
    for response in (first, second):
        assert response.status_code == 200, response.text
        assert response.content == b"\x01\x02\x03\x04"
        assert response.headers["x-audio-encoding"] == "float32"
        assert response.headers["x-audio-sample-rate"] == str(ask_ai_ws.ASK_AI_CONFIG["sample_rate"])
    assert len(FakeTTS.instances) == 1
    assert FakeTTS.instances[0].spoken == [ask_ai_ws.ASK_AI_GREETING]
    assert FakeTTS.instances[0].cleaned
    # A platform key only: a public route must never pick up a workspace's key.
    assert greeting_edges.asked == [("cartesia", None)]


async def test_greeting_provider_failure_is_not_cached(greeting_edges):
    app = build_app(ask_ai_ws.router)
    FakeTTS.error = ConnectionError("synthetic outage")
    failed = await call(app, "GET", "/api/v1/ask-ai/greeting")
    assert failed.status_code == 500
    assert FakeTTS.instances[0].cleaned
    FakeTTS.error = None
    retried = await call(app, "GET", "/api/v1/ask-ai/greeting")
    assert retried.status_code == 200 and retried.content == b"\x01\x02\x03\x04"
