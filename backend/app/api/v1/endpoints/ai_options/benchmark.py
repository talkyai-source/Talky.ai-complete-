"""POST /benchmark — full LLM+TTS pipeline latency probe."""
from __future__ import annotations
from app.core.error_handlers import safe_exception_message

import logging
import os
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from app.domain.services.ai_option_availability import unavailable_detail
from pydantic import BaseModel

from app.api.v1.dependencies import get_current_user
from app.core.security.api_security import rate_limit_dependency
from app.core.security.rbac import Permission, require_permission
from app.domain.models.ai_config import AIProviderConfig, CEREBRAS_MODELS, DEEPSEEK_MODELS, GEMINI_MODELS, OPENAI_MODELS
from app.domain.models.conversation import Message, MessageRole
from app.infrastructure.llm.cerebras import CerebrasLLMProvider
from app.infrastructure.llm.gemini import GeminiLLMProvider
from app.infrastructure.llm.groq import GroqLLMProvider
from app.infrastructure.llm.openai import OpenAILLMProvider
from app.infrastructure.tts.deepgram_tts import DeepgramTTSProvider
from app.infrastructure.tts.elevenlabs_tts import ElevenLabsTTSProvider
from app.infrastructure.tts.google_tts_streaming import GoogleTTSStreamingProvider

logger = logging.getLogger(__name__)

router = APIRouter(tags=["AI Options"])


class LatencyBenchmarkResponse(BaseModel):
    """Response from latency benchmark"""
    llm_first_token_ms: float
    llm_total_ms: float
    tts_first_audio_ms: float
    tts_total_ms: float
    total_pipeline_ms: float


def _select_benchmark_llm(config: AIProviderConfig, *, openai_key=None):
    """Pick the LLM provider the benchmark must drive, plus its API key.

    Decided by the config's provider (falling back to the model id's catalog
    for rows saved before ``llm_provider`` existed). Before this the benchmark
    knew only Gemini-or-Groq, so a Cerebras config was sent to Groq with the
    Cerebras model id and Groq answered 404 ``model_not_found`` (live 2026-09-02).
    """
    provider = (config.llm_provider or "").strip().lower()
    model = config.llm_model
    if provider == "openai" or model in {m.id for m in OPENAI_MODELS}:
        key = openai_key or os.getenv("OPENAI_API_KEY")
        if not key:
            raise HTTPException(status_code=503, detail=unavailable_detail("openai key missing"))
        return OpenAILLMProvider(), key
    if provider == "gemini" or model in {m.id for m in GEMINI_MODELS}:
        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=unavailable_detail("gemini key missing"),
            )
        return GeminiLLMProvider(), key
    if provider == "cerebras" or model in {m.id for m in CEREBRAS_MODELS}:
        key = os.getenv("CEREBRAS_API_KEY")
        if not key:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=unavailable_detail("cerebras key missing"),
            )
        return CerebrasLLMProvider(), key
    if provider == "deepseek" or model in {m.id for m in DEEPSEEK_MODELS}:
        from app.domain.services.credential_resolver import resolve_sync_env_only

        # DEEPSEEK_API_KEY plus the DEEPSEEK_API_KEYS pool (platform key rotation).
        key = resolve_sync_env_only("deepseek")
        if not key:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=unavailable_detail("deepseek key missing"),
            )
        from app.infrastructure.llm.deepseek import DeepSeekLLMProvider
        return DeepSeekLLMProvider(), key
    key = os.getenv("GROQ_API_KEY")
    if not key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=unavailable_detail("groq key missing"),
        )
    return GroqLLMProvider(), key


@router.post(
    "/benchmark",
    response_model=LatencyBenchmarkResponse,
    dependencies=[Depends(rate_limit_dependency), Depends(require_permission(Permission.TENANTS_UPDATE))],
)
async def run_benchmark(config: AIProviderConfig, current_user=Depends(get_current_user)):
    """
    Run a full pipeline latency benchmark.

    Tests LLM and TTS with the specified configuration.

    Args:
        config: AIProviderConfig to benchmark

    Returns:
        LatencyBenchmarkResponse with detailed latency metrics
    """
    import os as _os

    openai_key = None
    if config.llm_provider == "openai":
        from app.domain.services.credential_resolver import get_credential_resolver
        openai_key = await get_credential_resolver().resolve(
            "openai", tenant_id=getattr(current_user, "tenant_id", None),
        )
    llm, llm_key = _select_benchmark_llm(config, openai_key=openai_key)

    voice_id = config.tts_voice_id
    sample_rate = config.tts_sample_rate

    try:
        # Initialize providers
        await llm.initialize({
            "api_key": llm_key,
            "model": config.llm_model,
            "temperature": config.llm_temperature,
            "max_tokens": config.llm_max_tokens
        })

        if config.tts_provider == "google":
            backend_dir = _os.path.dirname(
                _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(__file__))))
            )
            creds_path = _os.path.join(backend_dir, "config", "google-service-account.json")
            if not _os.path.exists(creds_path):
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Google service account file not found",
                )
            _os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = creds_path
            tts = GoogleTTSStreamingProvider()
            await tts.initialize({"voice_id": voice_id, "sample_rate": sample_rate})
        elif config.tts_provider == "deepgram":
            if not os.getenv("DEEPGRAM_API_KEY"):
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=unavailable_detail("deepgram key missing"),
                )
            tts = DeepgramTTSProvider()
            await tts.initialize({"voice_id": voice_id, "sample_rate": sample_rate})
        elif config.tts_provider == "elevenlabs":
            if not os.getenv("ELEVENLABS_API_KEY"):
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=unavailable_detail("elevenlabs key missing"),
                )
            tts = ElevenLabsTTSProvider()
            await tts.initialize(
                {
                    "voice_id": voice_id,
                    "model_id": config.tts_model or "eleven_flash_v2_5",
                    "sample_rate": sample_rate,
                }
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported TTS provider '{config.tts_provider}' for benchmark",
            )

        # Benchmark LLM
        messages = [Message(role=MessageRole.USER, content="Hello, how are you?")]

        llm_start = time.time()
        llm_first_token_time: Optional[float] = None
        llm_response = ""

        async for token in llm.stream_chat(
            messages=messages,
            system_prompt="Be brief.",
            model=config.llm_model
        ):
            if llm_first_token_time is None:
                llm_first_token_time = time.time()
            llm_response += token

        llm_end = time.time()

        llm_first_token_ms = ((llm_first_token_time or llm_end) - llm_start) * 1000
        llm_total_ms = (llm_end - llm_start) * 1000

        # Benchmark TTS
        tts_start = time.time()
        tts_first_audio_time: Optional[float] = None

        async for chunk in tts.stream_synthesize(
            text=llm_response,
            voice_id=voice_id,
            sample_rate=sample_rate
        ):
            if tts_first_audio_time is None:
                tts_first_audio_time = time.time()

        tts_end = time.time()

        tts_first_audio_ms = ((tts_first_audio_time or tts_end) - tts_start) * 1000
        tts_total_ms = (tts_end - tts_start) * 1000

        # Cleanup
        await llm.cleanup()
        await tts.cleanup()

        return LatencyBenchmarkResponse(
            llm_first_token_ms=llm_first_token_ms,
            llm_total_ms=llm_total_ms,
            tts_first_audio_ms=tts_first_audio_ms,
            tts_total_ms=tts_total_ms,
            total_pipeline_ms=llm_total_ms + tts_total_ms
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=safe_exception_message(e, 'Benchmark failed.')
        )
