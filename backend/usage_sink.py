"""Pipeline tap that turns Pipecat's usage MetricsFrames into cost/token
accounting and rotates the per-turn request id.

Inserted as the last stage of the pipeline in bot.py. It only reacts to
``MetricsFrame`` (token/character/audio usage) and ``TranscriptionFrame``
(start of a new turn) and passes every frame through unchanged, so it is safe
to add without altering pipeline behavior.

Per-stage *latency* is intentionally not read from here: the STT/LLM/TTS
wrappers in resilient_services.py already time their own retried calls and
record that into the same histograms, which is the actual user-facing latency
including retries. Reading TTFB metrics here too would double-count.
"""

import asyncio

from loguru import logger
from pipecat.frames.frames import Frame, MetricsFrame, TranscriptionFrame
from pipecat.metrics.metrics import LLMUsageMetricsData, STTUsageMetricsData, TTSUsageMetricsData
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

import store
from observability import (
    INFERENCE_COST_USD_TOTAL,
    LLM_TOKENS_TOTAL,
    STT_AUDIO_SECONDS_TOTAL,
    TTS_CHARACTERS_TOTAL,
    llm_cost_usd,
    new_id,
    set_request_id,
    stt_cost_usd,
    tts_cost_usd,
)


class UsageAndMetricsSink(FrameProcessor):
    """Records token/character/audio usage and cost for one conversation."""

    def __init__(self, conversation_id: str):
        super().__init__()
        self._conversation_id = conversation_id

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, TranscriptionFrame):
            set_request_id(new_id("req_"))
        elif isinstance(frame, MetricsFrame):
            await self._handle_metrics(frame)

        await self.push_frame(frame, direction)

    async def _handle_metrics(self, frame: MetricsFrame):
        for item in frame.data:
            if isinstance(item, LLMUsageMetricsData):
                await self._record_llm_usage(item.value)
            elif isinstance(item, TTSUsageMetricsData):
                await self._record_tts_usage(item.value)
            elif isinstance(item, STTUsageMetricsData):
                await self._record_stt_usage(item.value.audio_seconds)

    async def _record_llm_usage(self, usage) -> None:
        cost = llm_cost_usd(usage.prompt_tokens, usage.completion_tokens)
        LLM_TOKENS_TOTAL.labels(kind="prompt").inc(usage.prompt_tokens)
        LLM_TOKENS_TOTAL.labels(kind="completion").inc(usage.completion_tokens)
        INFERENCE_COST_USD_TOTAL.labels(stage="llm").inc(cost)
        await asyncio.to_thread(
            store.record_usage_event,
            self._conversation_id,
            "llm",
            usage.prompt_tokens,
            usage.completion_tokens,
            0,
            0.0,
            cost,
        )
        logger.bind(
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cost_usd=round(cost, 6),
        ).info("LLM turn usage recorded")

    async def _record_tts_usage(self, characters: int) -> None:
        cost = tts_cost_usd(characters)
        TTS_CHARACTERS_TOTAL.inc(characters)
        INFERENCE_COST_USD_TOTAL.labels(stage="tts").inc(cost)
        await asyncio.to_thread(
            store.record_usage_event,
            self._conversation_id,
            "tts",
            0,
            0,
            characters,
            0.0,
            cost,
        )
        logger.bind(characters=characters, cost_usd=round(cost, 6)).info("TTS usage recorded")

    async def _record_stt_usage(self, audio_seconds: float) -> None:
        cost = stt_cost_usd(audio_seconds)
        STT_AUDIO_SECONDS_TOTAL.inc(audio_seconds)
        INFERENCE_COST_USD_TOTAL.labels(stage="stt").inc(cost)
        await asyncio.to_thread(
            store.record_usage_event,
            self._conversation_id,
            "stt",
            0,
            0,
            0,
            audio_seconds,
            cost,
        )
        logger.bind(audio_seconds=audio_seconds, cost_usd=round(cost, 6)).info("STT usage recorded")
