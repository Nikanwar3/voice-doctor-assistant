"""STT/LLM/TTS service subclasses that add bounded-retry, per-attempt timeouts,
and a spoken fallback on top of the plain Pipecat services used in bot.py.

Each provider call is wrapped close to where pipecat itself makes the network
call, rather than at the pipeline level, because pipecat's services are frame
processors with no single "call and get a response" shape we could wrap from
the outside. See each class's docstring for why that particular method is the
right place to retry.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable

from loguru import logger
from pipecat.frames.frames import ErrorFrame, TTSAudioRawFrame
from pipecat.services.elevenlabs.stt import ElevenLabsSTTService
from pipecat.services.elevenlabs.tts import ElevenLabsHttpTTSService
from pipecat.services.google.llm import GoogleLLMService

from observability import (
    STAGE_ERRORS_TOTAL,
    STAGE_FALLBACKS_TOTAL,
    STAGE_RETRIES_TOTAL,
    record_stage_latency,
    trace_stage,
)
from resilience import RetryConfig, Stage, StageExhaustedError, backoff_delay, call_with_retry, config_from_env

FALLBACK_STT_TEXT = "Sorry, I didn't catch that. Could you say that again?"
FALLBACK_LLM_TEXT = "Sorry, I'm having trouble right now. Could you repeat that?"
FALLBACK_TTS_TEXT = "Sorry, I'm having trouble speaking clearly right now."

OnFallback = Callable[[str], Awaitable[None]]


class ResilientSTTService(ElevenLabsSTTService):
    """ElevenLabs STT with retry/timeout/fallback around the transcription call.

    ``_transcribe_audio`` is a single HTTP POST with no side effects on
    failure, so retrying it wholesale is always safe — unlike a mid-stream TTS
    or LLM failure, there is no partial output a caller could hear twice.
    """

    def __init__(self, *, on_fallback: OnFallback, retry_config: RetryConfig | None = None, **kwargs):
        super().__init__(**kwargs)
        self._on_fallback = on_fallback
        self._retry_config = retry_config or config_from_env(Stage.STT)

    async def _transcribe_audio(self, audio_data: bytes) -> dict:
        bound_super = super()
        try:
            return await call_with_retry(
                lambda: bound_super._transcribe_audio(audio_data),
                stage=Stage.STT,
                config=self._retry_config,
            )
        except StageExhaustedError as exc:
            STAGE_FALLBACKS_TOTAL.labels(stage=Stage.STT.value).inc()
            logger.error(f"STT exhausted all retries, falling back to a spoken apology: {exc}")
            await self._on_fallback(FALLBACK_STT_TEXT)
            raise


class ResilientLLMService(GoogleLLMService):
    """GoogleLLMService with an extra bounded-retry layer around stream setup.

    Pipecat's own ``_stream_response`` already re-issues the request once if
    the *first* chunk stalls past ``stream_idle_timeout_secs`` (see
    ``retry_on_timeout`` on the base class, enabled in bot.py). That covers a
    request that goes silent after being accepted. It does not cover the
    request being rejected outright (e.g. a transient 5xx establishing the
    stream), which is what this wraps: multiple bounded, jittered-backoff
    attempts at establishing the stream itself, before pipecat's own
    mid-stream watchdog ever gets involved.
    """

    def __init__(self, *, on_fallback: OnFallback, retry_config: RetryConfig | None = None, **kwargs):
        super().__init__(**kwargs)
        self._on_fallback = on_fallback
        self._retry_config = retry_config or config_from_env(Stage.LLM)

    async def _stream_content(self, context):
        bound_super = super()
        try:
            return await call_with_retry(
                lambda: bound_super._stream_content(context),
                stage=Stage.LLM,
                config=self._retry_config,
            )
        except StageExhaustedError as exc:
            STAGE_FALLBACKS_TOTAL.labels(stage=Stage.LLM.value).inc()
            logger.error(f"LLM exhausted all retries, falling back to a spoken apology: {exc}")
            await self._on_fallback(FALLBACK_LLM_TEXT)
            raise


class ResilientTTSService(ElevenLabsHttpTTSService):
    """ElevenLabs TTS over HTTP (one request per utterance), not the
    persistent-websocket variant Pipecat also offers.

    Tradeoff: the websocket service streams lower latency, but a failure
    partway through an utterance happens *after* some audio already reached
    the caller's ears, so a retry there would risk replaying speech the
    caller already heard. The HTTP variant answers one utterance with one
    request, so on failure — before any audio byte has been yielded — it is
    always safe to retry the whole thing, and this class does so with bounded,
    jittered backoff, falling back to a spoken apology if every attempt fails.
    """

    def __init__(self, *, retry_config: RetryConfig | None = None, **kwargs):
        super().__init__(**kwargs)
        self._retry_config = retry_config or config_from_env(Stage.TTS)

    async def run_tts(self, text: str, context_id: str):
        last_exc: BaseException | None = None
        for attempt in range(self._retry_config.max_attempts):
            audio_yielded = False
            start = time.monotonic()
            try:
                async with trace_stage("tts.attempt", attempt=attempt + 1):
                    async with asyncio.timeout(self._retry_config.timeout_seconds):
                        async for frame in super().run_tts(text, context_id):
                            if isinstance(frame, TTSAudioRawFrame):
                                audio_yielded = True
                            if isinstance(frame, ErrorFrame) and not audio_yielded:
                                raise RuntimeError(frame.error)
                            yield frame
                record_stage_latency("tts", time.monotonic() - start)
                return
            except Exception as exc:  # noqa: BLE001 - any provider/transport failure is retryable
                last_exc = exc
                is_last_attempt = attempt == self._retry_config.max_attempts - 1
                logger.warning(
                    f"tts attempt {attempt + 1}/{self._retry_config.max_attempts} failed: {exc!r}"
                    + (" (giving up)" if is_last_attempt or audio_yielded else " (retrying)")
                )
                if audio_yielded or is_last_attempt:
                    break
                STAGE_RETRIES_TOTAL.labels(stage=Stage.TTS.value).inc()
                await asyncio.sleep(backoff_delay(attempt, self._retry_config))

        STAGE_ERRORS_TOTAL.labels(stage=Stage.TTS.value).inc()
        logger.error(f"TTS exhausted all retries: {last_exc!r}")

        # Guard against infinite recursion: if synthesizing the apology itself
        # fails, give up silently (no audio for this turn) instead of looping.
        if text == FALLBACK_TTS_TEXT:
            return
        STAGE_FALLBACKS_TOTAL.labels(stage=Stage.TTS.value).inc()
        async for frame in self.run_tts(FALLBACK_TTS_TEXT, context_id):
            yield frame
