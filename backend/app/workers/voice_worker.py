"""
Voice Pipeline Worker
Background worker for handling voice AI pipeline (STT -> LLM -> TTS)

Run as separate process:
    python -m app.workers.voice_worker
"""
import asyncio
import logging
import os
import signal
import json
import time
from datetime import datetime
from typing import Optional

from app.core.dotenv_compat import load_dotenv

# Load environment variables
load_dotenv()

try:
    import redis.asyncio as redis
except ImportError:
    raise ImportError("redis package not installed")

from app.domain.services.session_manager import SessionManager
from app.domain.services.voice_pipeline_service import VoicePipelineService
from app.domain.models.ai_config import GroqModel
from app.infrastructure.stt.deepgram_flux import DeepgramFluxSTTProvider
from app.infrastructure.llm.groq import GroqLLMProvider
from app.infrastructure.tts.factory import TTSFactory
from app.infrastructure.telephony.factory import MediaGatewayFactory


logger = logging.getLogger(__name__)

# Configure logging for worker
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)


class VoicePipelineWorker:
    """
    Background worker for voice pipeline processing.
    
    Responsibilities:
    - Listen for new call events via Redis pub/sub
    - Run STT -> LLM -> TTS pipeline for each active call
    - Handle call lifecycle (start, process, end)
    
    Architecture:
    - Runs as separate process from FastAPI and Dialer Worker
    - Subscribes to Redis channel for call events
    - Manages concurrent voice pipelines
    """
    
    # Redis pub/sub channel for call events
    CALL_CHANNEL = "voice:calls:active"
    
    def __init__(self):
        self._redis: Optional[redis.Redis] = None
        self._session_manager: Optional[SessionManager] = None
        
        # Load centralized config (cached singleton — zero runtime overhead)
        from app.core.voice_config import get_voice_config
        self._voice_config = get_voice_config()
        
        # Provider instances (lazy initialized)
        self._stt_provider: Optional[DeepgramFluxSTTProvider] = None
        self._llm_provider: Optional[GroqLLMProvider] = None
        self._tts_provider = None  # Created via TTSFactory
        self._media_gateway = None  # Created via MediaGatewayFactory
        
        # Active pipelines
        self._active_pipelines: dict[str, asyncio.Task] = {}
        
        self.running = False
        self._shutdown_done = False

        # Stats
        self._calls_handled = 0
        self._calls_failed = 0
    
    async def initialize(self) -> None:
        """Initialize connections and providers."""
        logger.info("Initializing Voice Pipeline Worker...")
        
        # Initialize Redis for pub/sub
        from app.core.container import redis_connection_url
        redis_url = redis_connection_url()
        self._redis = await redis.from_url(
            redis_url, decode_responses=True, socket_connect_timeout=3, socket_keepalive=True,
        )
        
        # Get session manager instance
        self._session_manager = await SessionManager.get_instance()
        
        # Initialize providers (lazy - they'll connect when needed)
        await self._initialize_providers()
        
        logger.info("Voice Pipeline Worker initialized successfully")
    
    async def _initialize_providers(self) -> None:
        """Initialize AI providers."""
        try:
            # STT Provider (Deepgram Flux)
            self._stt_provider = DeepgramFluxSTTProvider()
            await self._stt_provider.initialize({
                "api_key": os.getenv("DEEPGRAM_API_KEY"),
                "model": "flux-general-en"
            })
            
            # LLM Provider (Groq)
            self._llm_provider = GroqLLMProvider()
            await self._llm_provider.initialize({
                "api_key": os.getenv("GROQ_API_KEY"),
                "model": GroqModel.GPT_OSS_20B.value,
            })
            # Prime httpx HTTP/2 + TLS pool at worker boot so the first voice
            # session does not pay the cold-connect tax on its first turn.
            _warm_up = getattr(self._llm_provider, "warm_up", None)
            if _warm_up is not None:
                asyncio.create_task(_warm_up())
            
            # TTS Provider (via factory — config-driven)
            self._tts_provider = TTSFactory.create(self._voice_config.tts_provider, {})
            await self._tts_provider.initialize({
                "api_key": os.getenv("CARTESIA_API_KEY") or os.getenv("GOOGLE_TTS_API_KEY", ""),
            })
            
            # Media Gateway (browser gateway for web-based voice sessions)
            self._media_gateway = MediaGatewayFactory.create(self._voice_config.media_gateway_type)
            tts_provider = getattr(self._voice_config, "tts_provider", "google")
            # Providers that yield Float32 PCM must be declared here so the
            # media gateway applies the Float32→Int16 conversion.  Providers
            # that yield Int16 PCM directly are declared as "s16le".
            # google / google-streaming: yields Float32 after Int16→Float32 cast.
            # cartesia: converts Int16→Float32 inside stream_synthesize.
            # deepgram / elevenlabs: yield raw Int16 PCM.
            _F32_PROVIDERS = {"google", "google-streaming", "cartesia"}
            await self._media_gateway.initialize({
                "sample_rate": self._voice_config.tts_source_sample_rate,
                "channels": 1,
                "bit_depth": 16,
                "tts_source_format": "f32le" if tts_provider in _F32_PROVIDERS else "s16le",
            })
            
            logger.info("AI providers initialized")
            
        except Exception as e:
            logger.error(f"Failed to initialize providers: {e}")
            raise
    
    async def run(self) -> None:
        """
        Main worker loop.
        
        Subscribes to Redis pub/sub and handles call events.
        """
        await self.initialize()

        self.running = True

        # Liveness layer — mirrors DialerWorker.run(): a concurrent heartbeat
        # task that (a) writes a Redis heartbeat timestamp the health API
        # watches, and (b) sends the systemd READY=1 handshake once and pets
        # WATCHDOG=1 every tick. Runs on THIS event loop, so a wedged loop
        # (e.g. pubsub.listen() stuck, or a pipeline task deadlocking the
        # loop) stops petting the watchdog and systemd restarts the process.
        heartbeat_task = asyncio.create_task(self._heartbeat())

        try:
            while self.running:
                pubsub = None
                try:
                    pubsub = self._redis.pubsub()
                    await pubsub.subscribe(self.CALL_CHANNEL)
                    logger.info("Voice Pipeline Worker subscribed to %s", self.CALL_CHANNEL)
                    async for message in pubsub.listen():
                        if not self.running:
                            break

                        if message["type"] == "message":
                            try:
                                event = json.loads(message["data"])
                                await self._handle_event(event)
                            except json.JSONDecodeError as e:
                                logger.error(f"Invalid JSON in message: {e}")
                            except Exception as e:
                                logger.error(f"Error handling event: {e}", exc_info=True)

                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Voice event subscription lost: %s", type(exc).__name__)
                finally:
                    if pubsub is not None:
                        try:
                            await pubsub.aclose()
                        except Exception:
                            pass
                if self.running:
                    await asyncio.sleep(2)

        except asyncio.CancelledError:
            logger.info("Worker received cancellation signal")
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except (asyncio.CancelledError, Exception):
                pass
            await self.shutdown()
    
    async def _handle_event(self, event: dict) -> None:
        """Handle a call event."""
        event_type = event.get("event")
        call_id = event.get("call_id")
        
        if not call_id:
            logger.warning(f"Event missing call_id: {event}")
            return
        
        logger.info(f"Received event: {event_type} for call {call_id}")
        
        if event_type == "call_initiated":
            await self._start_pipeline(call_id, event)
        elif event_type == "call_answered":
            # Pipeline should already be started, just log
            logger.info(f"Call {call_id} answered")
        elif event_type == "call_ended":
            await self._stop_pipeline(call_id, event.get("reason", "unknown"))
        else:
            logger.debug(f"Unhandled event type: {event_type}")
    
    async def _start_pipeline(self, call_id: str, event: dict) -> None:
        """Start voice pipeline for a new call."""
        if call_id in self._active_pipelines:
            logger.warning(f"Pipeline already active for call {call_id}")
            return
        
        max_pipelines = getattr(self._voice_config, "max_concurrent_pipelines", 50)
        if len(self._active_pipelines) >= max_pipelines:
            logger.error(f"Max concurrent pipelines reached ({max_pipelines})")
            return
        
        # Create pipeline task
        task = asyncio.create_task(self._run_pipeline(call_id, event))
        self._active_pipelines[call_id] = task
        
        logger.info(f"Started pipeline for call {call_id}")
    
    async def _run_pipeline(self, call_id: str, event: dict) -> None:
        """Run the voice pipeline for a call."""
        try:
            # Get or create session
            session = await self._session_manager.get_session(call_id)
            
            if not session:
                # Create new session from event data
                session = await self._session_manager.create_session(
                    call_id=call_id,
                    campaign_id=event.get("campaign_id", ""),
                    lead_id=event.get("lead_id", ""),
                    provider_call_id=event.get("provider_call_id", call_id),
                    system_prompt="You are a helpful AI assistant.",  # Default, should come from campaign
                    voice_id=os.getenv("DEFAULT_VOICE_ID", "sonic"),
                    websocket=None,  # Will be set when WebSocket connects
                    tenant_id=event.get("tenant_id"),
                    talklee_call_id=event.get("talklee_call_id"),
                )
            
            # Create pipeline service
            pipeline = VoicePipelineService(
                stt_provider=self._stt_provider,
                llm_provider=self._llm_provider,
                tts_provider=self._tts_provider,
                media_gateway=self._media_gateway
            )
            
            # Run pipeline (this will block until call ends)
            await pipeline.start_pipeline(session)
            
            self._calls_handled += 1
            logger.info(f"Pipeline completed for call {call_id}")
            
        except asyncio.CancelledError:
            logger.info(f"Pipeline cancelled for call {call_id}")
        except Exception as e:
            self._calls_failed += 1
            logger.error(f"Pipeline error for call {call_id}: {e}", exc_info=True)
        finally:
            # Cleanup
            if call_id in self._active_pipelines:
                del self._active_pipelines[call_id]
            
            # End session
            await self._session_manager.end_session(call_id, reason="pipeline_completed")
    
    async def _stop_pipeline(self, call_id: str, reason: str) -> None:
        """Stop voice pipeline for a call."""
        if call_id not in self._active_pipelines:
            logger.debug(f"No active pipeline for call {call_id}")
            return
        
        # Cancel the pipeline task
        task = self._active_pipelines[call_id]
        task.cancel()
        
        try:
            await task
        except asyncio.CancelledError:
            pass
        
        logger.info(f"Stopped pipeline for call {call_id}: {reason}")
    
    async def shutdown(self) -> None:
        """Graceful shutdown. Idempotent — safe to call from both run()'s
        finally and main()'s finally."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        logger.info("Shutting down Voice Pipeline Worker...")
        self.running = False
        
        # Cancel all active pipelines
        for call_id, task in list(self._active_pipelines.items()):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        
        self._active_pipelines.clear()
        
        # Close connections
        if self._redis:
            await self._redis.close()
        
        if self._session_manager:
            await self._session_manager.shutdown()
        
        # Cleanup providers
        if self._stt_provider:
            await self._stt_provider.cleanup()
        if self._llm_provider:
            await self._llm_provider.cleanup()
        if self._tts_provider:
            await self._tts_provider.cleanup()
        if self._media_gateway:
            await self._media_gateway.cleanup()
        
        logger.info(
            f"Voice Pipeline Worker shutdown complete. "
            f"Handled: {self._calls_handled}, Failed: {self._calls_failed}"
        )
    
    def get_stats(self) -> dict:
        """Get worker statistics."""
        return {
            "running": self.running,
            "active_pipelines": len(self._active_pipelines),
            "calls_handled": self._calls_handled,
            "calls_failed": self._calls_failed,
            "active_call_ids": list(self._active_pipelines.keys())
        }

    # Redis key the health API (/api/v1/healthz/workers) watches to tell a
    # live worker from a dead/hung one. TTL is set > 2x the heartbeat interval
    # so a single slow tick never makes a healthy worker look stale, but a
    # dead/hung worker's key expires and the probe flips to 503. Mirrors
    # DialerWorker.HEARTBEAT_REDIS_KEY / HEARTBEAT_TTL.
    HEARTBEAT_TTL = 180
    HEARTBEAT_REDIS_KEY = "voice:heartbeat_ts"

    async def _heartbeat(self) -> None:
        """Liveness heartbeat loop — the single place this worker proves it is
        alive to both Redis (for the health API) and systemd (watchdog).

        Layers:
          1. Redis: ``SETEX voice:heartbeat_ts <ttl> <epoch>`` each tick so
             ``/api/v1/healthz/workers`` can report age/health. Wrapped in
             try/except — Redis being down must never kill the heartbeat loop
             (and thus stop petting the systemd watchdog and trigger a restart
             for a Redis outage that the worker itself survives).
          2. systemd: ``READY=1`` once at entry (satisfies ``Type=notify``)
             then ``WATCHDOG=1`` every tick. No-op when ``$NOTIFY_SOCKET`` is
             unset (dev/local).
        """
        from app.core.sd_notify import SystemdNotifier

        notifier = SystemdNotifier()
        notifier.notify_ready()

        interval = self._voice_config.worker_heartbeat_interval
        while self.running:
            logger.info(
                f"heartbeat: active_pipelines={len(self._active_pipelines)}, "
                f"calls_handled={self._calls_handled}, "
                f"calls_failed={self._calls_failed}"
            )

            # Layer 1 — Redis heartbeat for the health API. Best-effort.
            try:
                if self._redis is not None:
                    await self._redis.setex(
                        self.HEARTBEAT_REDIS_KEY,
                        self.HEARTBEAT_TTL,
                        str(time.time()),
                    )
                    from app.core.operational_alerts import host_suffix

                    suffix = host_suffix()
                    if suffix:
                        await self._redis.setex(
                            self.HEARTBEAT_REDIS_KEY + suffix, self.HEARTBEAT_TTL, str(time.time())
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("heartbeat: redis write failed: %s", exc)

            # Layer 2 — pet the systemd watchdog from the live loop.
            notifier.notify_watchdog()

            await asyncio.sleep(interval)


async def main():
    """Entry point for running voice worker as separate process."""
    from app.core.sentry_init import init_sentry
    init_sentry()
    from app.core.voice_config import get_voice_config
    _vc = get_voice_config()

    # Configure logging from config
    logging.getLogger().setLevel(getattr(logging, _vc.worker_log_level, logging.INFO))

    worker = VoicePipelineWorker()

    # Handle shutdown signals
    loop = asyncio.get_event_loop()
    run_task = asyncio.ensure_future(worker.run())

    def signal_handler():
        logger.info("Received shutdown signal")
        worker.running = False
        # The run loop blocks on pubsub.listen(); flipping `running` alone does
        # NOT unblock it (an idle worker may never get another message), so the
        # process would hang until systemd's 90s TimeoutStopSec SIGKILLs it.
        # Cancel the run task to interrupt the blocked await and shut down now.
        run_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, signal_handler)

    try:
        await run_task
    except asyncio.CancelledError:
        logger.info("Voice Pipeline Worker run cancelled — shutting down")
    except KeyboardInterrupt:
        logger.info("Worker interrupted by user")
    finally:
        await worker.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
